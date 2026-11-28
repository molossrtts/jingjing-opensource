# 千里目（patrol）—— 内容巡检内核

**一句话**：抓源 → 判档 → 写笔记，一条能独立跑的内容流水线。

内核**零第三方依赖**（全部标准库），**不依赖任何宿主**——不需要会话、不需要插件、不需要 DSH 在跑。
计划任务直接调它就行，写个 cron 也能跑。

---

## 它解决什么问题

每天有很多信息源（RSS、Hacker News、arXiv、B 站、行业站），但：

- 看不过来，而且**大部分不值得看**
- 值得看的那些，过两周就找不到原文了
- 手动整理成笔记，成本比读还高

千里目做的是：**按你定的标准给每条内容打档，只在够格的时候写笔记**。
判档是一次 API 调用（不拼历史、不走会话），所以比把内容丢给聊天模型便宜一个数量级。

---

## 需要什么

| 项 | 要求 |
|---|---|
| Python | 3.9+（用了 `ON CONFLICT`，需要 SQLite 3.24+；3.9 自带 3.31，够） |
| 判档模型 | **任意 OpenAI 兼容的 chat/completions 端点**——DeepSeek 官方、Ollama、LM Studio、vLLM 都行 |
| 笔记库 | 一个目录即可。**装 Obsidian 更好但不必须**（界面内有内置预览） |

**判档模型需要能把结果输出成 JSON**（代码要求 `response_format: json_object`）。
本地小模型如果不受约束地输出大段文字，判档会失败——选模型时优先挑指令跟随好的。

---

## 快速开始

```powershell
python -m patrol init        # 生成示例配置 patrol.config.json
python -m patrol sources     # 看配了哪些源
python -m patrol fetch       # 只抓，不判（零成本，先确认抓得对不对）
python -m patrol judge       # 只判（花钱，消费队列）
python -m patrol stats       # 最近几天统计
```

**先 fetch 后 judge 是刻意的**：抓取零成本、判档花钱。
调一个新源时先只看 fetch，确认抓到的东西对，再开 judge——否则会一直烧钱调源。

⚠️ **`notes_root` 不配 = 一条笔记都不会写。**
这是刻意的：不往别人的目录里乱写。但程序**也不会退到临时目录假装成功**，
所以 `judge` 完看到「判了 30 条 / 写了 0 篇」时，先检查这一项。

---

## 四种跑法（同一份内核）

```powershell
python -m patrol run --once     # 独立程序，计划任务直接跑
python -m patrol serve --port 7712   # HTTP API + 单文件 Web 界面
python -m patrol.mcp            # MCP server（给 DSH 等宿主当工具用，5 个工具）
python -m patrol fetch          # 手动
```

**MCP 5 个工具**：`patrol_search`（搜已攒的内容）/ `patrol_fetch`（抓）/ `patrol_judge`（判）/
`patrol_stats`（统计）/ `patrol_sources`（源清单）。查资料时先问 `patrol_search`，零成本秒回。

计划任务示例（每天 6 次）：

```powershell
schtasks /Create /TN "PatrolServe" /SC DAILY /MO 1 /RI 240 /DU 24:00 `
  /TR "python -m patrol --config <配置绝对路径> serve --port 7712"
```

不想手敲的话，CLI 里有安装命令：

```powershell
python -m patrol autostart install     # 装开机自启（内部就是上面的 schtasks，加了日志包装）
python -m patrol autostart status      # 看装没装、上次跑成什么样
python -m patrol autostart print       # 只打印将要做的事，不执行
```

---

## 加数据源：改配置，不改代码

```json
{
  "sources": [
    {"name": "少数派",   "type": "rss",  "url": "https://sspai.com/feed", "quota": 6},
    {"name": "Hacker News", "type": "api", "url": "https://hn.algolia.com/api/v1/search?tags=front_page",
     "path": "hits", "fields": {"title": "title", "url": "url", "summary": "story_text"}, "quota": 10}
  ]
}
```

**五种类型**：

| 类型 | 适用 | 关键配置 |
|---|---|---|
| `rss` | RSS / Atom | 只要 url |
| `html` | 任何网页 | url（自动抽内容链接） |
| `api` | JSON 接口 | url + `path`（列表在哪层）+ `fields`（字段映射） |
| `bili` | B 站 | 用 `up`（UP 主 mid）或 `keyword`（搜索词） |
| `auto` | 让程序自己嗅探 | 给 url，`sniff_type` 认它属于上面哪一种 |

只有「格式是全新的」才需要写新 parser（在 `sources/` 下加一个类、末尾 `register`）。

**源级调节**（不是每轮都要抓的源）：

```json
{"name": "某站", "url": "...", "quota": 10,
 "min_interval_minutes": 180}     // 这个源 3 小时才抓一次，不占每轮预算
```

---

## 判档：三档 + 14 簇

| 档 | 意思 | 默认处理 |
|---|---|---|
| **3 深度** | 有具体的人在做具体的事、有数据、有反面 | 写详细笔记（摘要 + 要点 + 我的判断三节） |
| **2 值得看** | 有观点但缺证据，或老话题新角度 | 写笔记（摘要一节） |
| **1 速览** | 只有标题价值 | 写简略笔记（不单开小节） |

**每档写不写、写多细，各自可配**（`output.note_mode`）：

```json
{"note_mode": {"1": "brief", "2": "detail", "3": "detail"}}
```

值可以是 `skip`（不写）/ `brief`（一行）/ `detail`（分节）。

**簇是闭合列表**（`judge.py` 的 `CLUSTERS`，14 个：AI 实操 / 技术工具 / 写作 / 医学健康 /
命理易学 / 哲学思想 / 地理科普 / 基层治理 / 心理学 / 健身武术 / 生活 / 社会时事 /
经济学通识 / 语言传播），模型自造的名字一律丢弃——否则会出现「技术工具」和
「技术工具(默认五组关键词)」两个目录，统计和目录双分裂。

---

## 笔记落点

按**簇**分目录，来源写进 **frontmatter**，**不占目录层级**——
笔记库的价值在「按话题找」，而「哪个源产出多」那种统计归账本。

```
<notes_root>/
├── 技术工具/
│   └── 20261121 浅评 macOS 27.3 权限控制.md
├── AI 实操/
└── ...
```

**点开笔记用什么程序，可配且有优先级**（`output.viewers`）：

```json
{"viewers": [
  {"kind": "obsidian"},
  {"kind": "system"},
  {"kind": "command", "cmd": "code {path}"}
]}
```

`obsidian` 打不开（路径不在 vault 里）会自动降级到 `system`，不让用户直面失败。
**没有 Obsidian 也能用**——`serve` 起来后界面里有内置预览。

---

## 目录

```
patrol/
├── __main__.py      CLI 入口（run / fetch / judge / stats / sources / serve / init / autostart）
├── config.py        配置（三层：DEFAULTS + default.config.json + 用户文件）
├── http.py          统一 HTTP（超时/重试/UA/gzip，代理失败自动降级直连）
├── fetch.py         抓取编排（并发、预算、源级间隔、冷却）
├── judge.py         判档（三档 + 簇 + 译名，一次 API 调用）
├── notes.py         写笔记（按档位详略、按簇分目录、永久笔记提炼）
├── store.py         SQLite：seen / queue / ledger / source_runs 四张表
├── pipeline.py      主流程（抓 → 判 → 写 → 下载 → 转写 → 记账）
├── evolve.py        方向池自动升降、源配额调整
├── report.py        巡检日报
├── download.py      视频下载
├── transcribe.py    转写编排      asr.py  转写实现（本地 faster-whisper / 云端 API）
├── write.py         评论（默认关闭，见「已知边界」）
├── server.py        HTTP API + 单文件 Web 界面（web/index.html）
├── mcp.py           MCP server（5 个工具）
├── auto_loop.py     后台自动跑（时间窗 + 每日额度）
├── autostart.py     计划任务安装
├── llm_probe.py     模型端点探测
├── bili_api.py      B 站接口封装
├── import_seen.py   历史去重数据导入
├── _base.py         HTTP/配置层工具      _util.py  流程层工具
├── sources/         数据源
│   ├── base.py        基类 + 注册表 + 类型嗅探
│   └── rss.py  html.py  api.py  bili.py
└── tools/           验收与打包（不参与运行，见「测试」）
    ├── regression.py      回归 40 项
    ├── api-snapshot.py    接口结构快照
    ├── route-list.py      路由清单
    ├── verify-*.py        各种功能验收
    ├── release.ps1        发版脚本
    └── Patrol.spec        PyInstaller 配置
```

数据落在 `tmp/patrol.db`（SQLite）：

| 表 | 装什么 |
|---|---|
| `seen` | 见过的（去重，永久） |
| `queue` | 抓到但没判档的 |
| `ledger` | 判过档的（含理由、笔记路径、转写状态） |
| `source_runs` | 每个源每一轮抓得怎么样（成败、条数、原因） |

**为什么 `source_runs` 和 `ledger` 分开**：前者记**尝试**，后者记**成果**。
只有成果表的话，「抓到了但都是低分」和「压根没抓到」长得一模一样，
而这两件事的处置正相反——前者该淘汰源，后者该查网络。

---

## 测试

```powershell
cd tools
python regression.py            # 40 项，离线几秒，退出码 0 = 全过
python api-snapshot.py --diff   # 接口结构有没有退化
python route-list.py --diff     # 路由有没有漏（改 server.py 必跑）
python verify-full-round.py     # 端到端真跑一轮（在线，花 API 钱）
```

`regression.py` 里有 10 项是**功能级**的——不是 grep 源码，而是**真调一次**再断言副作用
（建临时库调 `record()` 看账本多没多一条、调 `_write_note()` 看文件写没写出来）。
因为「删掉一段代码」这类事故，文本检查抓不到。

**路径不再硬编码**（`tools/_paths.py` 负责解析，三级定位）：

1. 环境变量 `PATROL_TOOLS` —— 显式指定，CI / 多环境最可靠
2. 从 `_paths.py` 自己的位置反推（它在 `<包名>/tools/`，往上两级就是包父目录）
3. 已经能 `import patrol` 时反推（兼容「工具和包同层」的老布局）

所以 **clone 到任何目录都能跑**，不用改代码。

> ⚠️ **工具必须在 `tools/` 子目录，不能和源码放同一层。**
> 否则 Python 把脚本目录放进 `sys.path[0]`，`import http` 会命中内核自己的
> `http.py`，标准库被遮蔽，报 `No module named 'http.client'`。

---

## 已知边界

- **`html` 源质量取决于站点**：只抓得到标题（没有摘要）的站，判档基本全是 1 档。
  想要 2-3 档，用 `rss` 或 `api`（它们带摘要）。
- **`notes_root` 没配 = 只记账本不写笔记**。刻意如此，见「快速开始」。
- **某些站会硬风控**：实测 B 站的空间接口对固定 IP 会持续返回 `-352` 风控，
  换接口、换 cookie 都无效，只能降频或换出口。这类源建议配 `min_interval_minutes`。
- **`write`（发评论）默认关闭**，需要三道闸同时满足才会真的发出去。
  **发动态没实现**——那是不可逆的对外操作，没接。
- **本地小模型判档未实测**：代码支持任意 OpenAI 兼容端点，但判档要求模型稳定返回 JSON。
  指令跟随差的模型会失败，需要自己验。

---

## 设计取舍

**为什么内核零依赖**：宿主换会话、换代、重启都不该影响抓取。
依赖方向必须是 `外壳 → 内核`，反过来就成了「外壳一挂，巡检全停」。

**为什么分 fetch / judge**：成本差一个数量级。混在一起的话，调一个源就要同时烧抓取和判断的钱。

**为什么用 SQLite 不用 jsonl**：去重要按主键查。全量扫再全量写，文件越大越慢，
而且多个进程各写一份会互相覆盖。

**为什么一次只发一条给模型**：判档不拼历史、不走会话。这是省 token 的关键——
比把内容丢进对话便宜一个数量级，代价是失去上下文（但判档本来也不需要上下文）。

---

## License

**MIT** —— 拿去用、改、闭源、商用都行，保留版权声明即可。全文见 [LICENSE](LICENSE)。