# patrol —— 内容巡检内核

**一句话**：抓源 → 初筛 → 判档 → 写笔记，一条独立运行的流水线。

**关键设计：内核零 DSH 依赖。** 它不需要会话、不需要插件、不需要 DSH 在跑。
计划任务直接调它就行，也不受「会话换代」影响。

---

## 快速开始

```powershell
# 工作目录加进 PYTHONPATH（或 cd 到 tools/）
$env:PYTHONPATH = (Get-Location).Path + "\tools"

python -m patrol init          # 生成示例配置 tools/patrol.config.json
python -m patrol sources       # 看配了哪些源
python -m patrol fetch         # 只抓，不判（零成本，先看抓得对不对）
python -m patrol judge         # 只判（花钱，消费队列）
python -m patrol stats         # 最近几天统计
```

**先 fetch 后 judge** 是刻意的：抓取零成本、判断花钱。调一个新源的时候先只看 fetch，
确认抓到的东西对，再开 judge——否则会一直烧钱调源。

---

## 三种跑法（同一份内核）

```powershell
python -m patrol run --once     # 独立程序，计划任务直接跑
python -m patrol.mcp            # MCP server（给 DSH 当工具用，未实现，见下）
python -m patrol fetch          # 手动
```

计划任务示例（每天 6 次）：

```powershell
schtasks /Create /TN "DSH-Patrol" /SC DAILY /MO 1 /RI 240 /DU 24:00 `
  /TR "python -m patrol run --once"
```

---

## 加数据源：改配置，不改代码

`tools/patrol.config.json`：

```json
{
  "sources": [
    {"name": "少数派",   "type": "rss",  "url": "https://sspai.com/feed", "quota": 1},
    {"name": "GitHub",  "type": "html", "url": "https://github.com/trending", "quota": 3},
    {"name": "arXiv",   "type": "api",  "url": "http://export.arxiv.org/api/query?...",
     "path": "", "fields": {"title": "title", "url": "id", "summary": "summary"}, "quota": 3}
  ]
}
```

**三种类型覆盖绝大多数源**：

| 类型 | 适用 | 关键配置 |
|---|---|---|
| `rss` | RSS / Atom | 只要 url |
| `html` | 任何网页 | url（自动抽内容链接） |
| `api` | JSON 接口 | url + `path`（列表在哪层）+ `fields`（字段映射） |

只有「格式是全新的」才需要写新 parser（在 `sources/` 下加一个类、末尾 `register`）。

---

## 判档：三档，对应三种处理

| 档 | 意思 | 处理 |
|---|---|---|
| **3 深度** | 有具体的人在做具体的事、有数据、有反面 | 写完整笔记（带「待补」占位） |
| **2 值得看** | 有观点但缺证据，或老话题新角度 | 写短笔记 |
| **1 速览** | 只有标题价值 | 只进账本 |

判档走**内置 API**（DeepSeek），**一次只发一条标题+摘要**，不拼历史、不走会话。
这是省 token 的关键——比走会话便宜一个数量级。

配置在 `judge` 段，`min_tier` 决定多低就不写了。

---

## 笔记落点

按**簇**分目录，和笔记库现有的 14 个簇同级：

```
D:\笔记库\视频随笔\
├── 技术工具\
│   └── 20261121 浅评 macOS 27.3 权限控制.md
├── AI 实操\
└── ...
```

来源写进 **frontmatter**（`source:` / `cluster:` / `tier:` / `captured:`），**不占目录层级**——
笔记库的价值在「按话题找」，而「哪个源产出多」那种统计归账本。

簇是**闭合列表**（`judge.py` 的 `CLUSTERS`），模型自造的名字一律丢弃——否则会出现
「技术工具」和「技术工具(默认五组关键词)」两个目录，统计和目录双分裂。

`tier < min_tier`（默认 2）的内容**只进数据库，不写文件**——只有标题价值的东西不该污染笔记库。

## 目录

```
patrol/
├── __init__.py
├── __main__.py      CLI 入口
├── config.py        配置（两层：默认 + 用户）
├── http.py          统一 HTTP（超时/重试/UA/gzip）
├── sources/         数据源
│   ├── base.py        基类 + 注册表
│   ├── rss.py
│   ├── html.py
│   └── api.py
├── judge.py         判档（内置 API）
├── store.py         SQLite：seen / queue / ledger
└── pipeline.py      主流程
```

数据落在 `tmp/patrol.db`（SQLite），三张表：`seen`（去重）、`queue`（待判）、`ledger`（判过的）。

---

## 已知边界

- **`html` 源质量取决于站点**：只抓得到标题（没有摘要）的站，判档基本全是 1 档。
  想要 2-3 档，用 `rss` 或 `api`（它们带摘要）。
- **MCP 外壳还没写**：`python -m patrol.mcp` 是下一步。
- **转写（ASR）只是配置占位**，还没接。
- **`notes_root` 没配 = 只记账本不写笔记**。这是刻意的：不往别人的笔记库里乱写。

---

## 为什么这么做（设计取舍）

**为什么内核零依赖**：DSH 换会话、换代、重启都不该影响抓取。
依赖方向必须是 `外壳 → 内核`，反过来就成了「DSH 一挂，巡检全停」。

**为什么分 fetch / judge**：成本差一个数量级。混在一起的话，调一个源就要同时烧抓取和判断的钱。

**为什么用 SQLite 不用 jsonl**：去重要按主键查。`seen.md` 那种全量扫再全量写，
文件越大越慢，而且两个系统各写一份会互相覆盖。
