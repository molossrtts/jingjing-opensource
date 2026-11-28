# Patrol（千里目）桌面版

把 `tools\patrol\`（纯 Python 内核）打包成 Windows exe，双击即用。

**源码不在这里**——内核只有一份，在主区：

```
C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools\patrol\
```

本目录只放**打包工程**（入口壳 + 构建产物 + 发版记录）。

---

## 怎么打包

```powershell
# PyInstaller 装在 D 盘（不占 C 盘）
$env:PYTHONPATH = "D:\tools\pyinstaller"

python -m PyInstaller --noconfirm --clean --onedir --console --name Patrol `
  --paths "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools" `
  --add-data "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools\patrol\web;web" `
  --distpath "D:\Code\src\patrol-exe\dist" `
  --workpath "D:\Code\src\patrol-exe\build" `
  --specpath "D:\Code\src\patrol-exe" `
  "D:\Code\src\patrol-exe\launcher.py"
```

产物：`dist\Patrol\Patrol.exe`（整个 `Patrol\` 目录一起发，别只发 exe）。

> ⚠️ **不要把 `--console` 改成 `--windowed`。**
> `server.py` 里 `_stderr = __import__("sys").stderr`，windowed 模式下 `sys.stderr` 是 `None`，
> 下一行 `.write` 会直接 `AttributeError` 崩掉。
> 要消掉黑框，必须先把它改成「stderr 为 None 时落到日志文件」，再改打包参数。
> **写在这里是因为：改参数的人一定是被「黑框好丑」这个念头推过来的，警告放在命令旁边才看得到。**

## 一条命令发版（推荐，别手敲上面那串）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\release.ps1
```

八步固定顺序，**任一步失败立刻停**（不会带着脏状态往下走）：

| # | 步骤 | 拦什么 |
|---|---|---|
| 1 | 读内核版本 | 内核不在预期位置 |
| 2 | `-Bump patch\|minor\|major`（可选） | 改版本号前先备份 `.py` |
| 3 | 检查 git 干净 | tag 打在脏树上 |
| 4 | PyInstaller 打包 | 打包失败（日志在 `build\pyinstaller.log`） |
| 5 | 跑 `verify-exe.ps1` | **0 失败且 0 跳过**才算过 |
| 6 | 断言 `Patrol.exe --version` == 内核版本 | 打包用了旧内核 |
| 7 | `git tag vX.Y.Z` | tag 已存在 |
| 8 | 归档 `releases\vX.Y.Z\` + `RELEASE.md` | — |

**版本号只有一处真源**：`tools\patrol\__init__.py` 的 `__version__`。这边不建 VERSION 文件——
两个地方各存一份，迟早对不上。`-Version` 参数只用于「确认」，和内核不一致会直接拒绝。

`RELEASE.md` 里记：打包时间、内核版本、内核 `__init__.py` 的 SHA256、打包工程 commit、
验收结果、`Patrol.exe` 的 SHA256。`releases\` 不入库（二进制），靠 tag + 这份 md 追溯。

## 验收（每次重打包后跑，别手点）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\verify-exe.ps1
```

14 项一次跑完：拷走再测、无配置启动、`/api/ping`、首页/静态资源、单实例、`init`、`sources` 非空、
配置写回、重启后仍在、真实抓取（`-SkipFetch` 可跳过联网）、账本落点、服务端兜底（4b）、
ASR 降级路径、写操作闸门。

**失败项会直接打印归属提示**：「没退出 → SO_REUSEADDR 双绑」「空数组 → USER_FILE 指错」
「重启丢了 → 写回路径不对」——不用对着清单逐条猜哪一类。

**「服务端兜底（4b）」单独说明**：主链路里「改不存在的字段被拒」是 **LLM 自己拒的**，
那只证明「模型守规矩」，不证明「服务端能拦」。`verify-guard.py` 把模型 mock 成乱来的
（越界路径 / 类型不符 / 不回 JSON），验证**最后一道闸**——就算模型被换掉、或被 prompt 注入绕过，
配置也必须改不动。它**离线跑，不花 API 钱**。

退出码 `0` = 全过**且 0 跳过**，`1` = 有失败**或有跳过**。

⚠️ **`-SkipFetch` 会让「真实抓取」计入「跳过」，退出码变 1**——**跳过不算通过**，那不是验收完成。
要发「全过」的结论，必须跑不带 `-SkipFetch` 的全量。
⚠️ 脚本是 **UTF-8 with BOM**，用编辑器改完如果 BOM 丢了，PowerShell 5.1 会按 GBK 解中文导致语法错——
用 `edit` 工具改它之前先确认这一点。

## 什么算「通过」

这个项目的验收是围绕「**防假通过**」建的。四条最容易骗过自己的：

| 看起来像通过 | 实际上 | 该怎么判 |
|---|---|---|
| `exit 0` | 脚本跑完了，不代表事情做成了 | 看它**该改变的那个东西**变没变 |
| `ok: true` | 只证明没抛异常（fire-and-forget） | 看副作用、看目标状态变没变 |
| **跳过** | **没测和测过了长得一样** | 跳过单列，且**退出码非 0** |
| `12/12` | 除非它是「0 跳过」，否则不是测了 12 项 | 看汇总的第三个数（现在是 14 项） |

还有一条常被忽略：**「该拒的拒了」必须配「该过的过了」**。
一个「全都拒绝」的服务端能让所有越界测试全绿——它安全得没法用。所以 `verify-guard.py` 里专门有一条阳性对照。

**这条对你新写的测试同样适用**：先问自己「**如果它坏了，我会看到什么？**」——
答不出具体差异，就等于没测。

## 怎么用

| 操作 | 结果 |
|---|---|
| 双击 `Patrol.exe` | 起服务并自动开浏览器 `http://127.0.0.1:7712/` |
| `Patrol.exe fetch` | 只抓一轮（零成本） |
| `Patrol.exe judge` | 只判一轮（花钱） |
| `Patrol.exe stats` | 最近统计 |
| `Patrol.exe --version` | 打印 `patrol X.Y.Z`（版本号来自内核 `__init__.py`） |
| `Patrol.exe init` | 生成示例配置 |
| 主界面 | **一屏三栏，页面不滚动**：左=数据源概览（点一行开设置）、中=统计+抓取/判档/跑一轮+日志、右=对话（含模型选择器） |
| 「设置」弹窗 | 所有配置项（数据源增删改、判档、对话、转写、上限）；原始 JSON 收在「高级」折叠里 |
| 「B站工具」弹窗 | 鱼塘能力的入口：只读（热门/排行/搜索/用户）+ 写操作（评论已接、动态待接、投稿不做） |
| 对话框右下角 | **一个总体模型下拉**（判档和对话共用）；改它即写 `llm.model` / `llm.api` |
| 浏览器里的「对话」区 | **用自然语言改配置 / 问状态**（不是聊天机器人），改完显示 `旧值 → 新值` |

配置文件：**`Patrol.exe` 旁边的 `patrol.config.json`**（首次运行没有也能启动，走默认值）。
账本/队列/数据库也在 exe 旁边 `tmp\`。

### 对话区能做什么

| 能做 | 例子 |
|---|---|
| 改配置（单字段） | 「把每轮最多处理条数改成 31」→ 显示 `limits.max_items_per_run：30 → 31` |
| 问状态 | 「现在配了哪些数据源」→ 直接回答 |
| 填 key | 界面上有密码框，或走环境变量 |

| 不能做 | 原因 |
|---|---|
| 触发抓取 / 判档 | 风险高，刻意不开放 |
| 执行任何命令 | 同上 |
| 新建不存在的字段 | 白名单 + 存在性检查，只能改已有的 |
| 整份覆盖配置 | 动作是**单字段**的，改错只错一处，还能回显 from → to |

**实现要点**：模型只返回 `{"action":"set_config","path":"...","value":...}` 或 `{"action":"none","reply":"..."}`，
服务端做三层校验（顶层白名单 → 路径必须已存在 → 类型一致）再写入。**不让它产整份 JSON 补丁**——写错一个字段就会把用户配置冲掉。

API key 在系统提示里会被 `_redact` 打码（`chat.api_key` 和 `judge.api_key` **都会**），不明文发给模型。

## ASR 转写（默认关）

没有 AI 字幕的 B站视频，可以转写后喂给判档。**默认 `asr.enabled: false`**——它是重活
（下载音频 + ffmpeg 解码 + faster-whisper 转写，一条几十秒到几分钟）。

开启需要三样：

1. `faster-whisper`（装在某个 Python 环境里，用 `asr.python` 指过去）
2. whisper 模型（`WHISPER_MODELS_DIR` 指向的目录；没有会自动下载）
3. `ffmpeg`（默认从 PATH 找，可配 `asr.ffmpeg`）

```json
"asr": {
  "enabled": true,
  "python": "D:\\venvs\\asr\\Scripts\\python.exe",
  "model": "small",
  "max_per_run": 3,
  "max_seconds": 900
}
```

**给别人用时要说明**：exe 里没有 Python、没有 faster-whisper、没有模型——
**ASR 在别人机器上默认不可用**，属于能力降级：抓取 / 判档 / 写笔记照常，只是没字幕的视频摘要会比较短。

**本机实测（2026-11-21）**：`BV1wKH36sEnL`（八极拳小架一路）→ **24.4 秒转出 290 字**，跑的是 CPU。

⚠️ 这台机器有 GPU 但**缺 `cublas64_12.dll`**，CUDA 会在**推理第一步**才失败（模型能加载、跑起来才报）-
所以 worker 把 `transcribe` 也包在 try 里，失败自动退回 CPU——**能转，但慢**。
想用 GPU：装 `nvidia-cublas-cu12` / `nvidia-cudnn-cu12`；或者直接设 `"device": "cpu"`，省一次注定失败的尝试。

失败一律静默降级成空串（`asr.py` 每一层都兜住），**不会拖垮整条流水线**。
转写结果缓存在 `asr-cache\<bvid>.txt`，同一个视频不会重复转。

## 写操作（默认关，三道闸）

支持**评论**（`POST /api/write/comment`）。**默认 `write.enabled: false`**，且每次请求必须 `confirm: true`：

1. 配置 `write.enabled = true`
2. 请求体 `confirm: true`（传字符串 `"true"` 不算）
3. 内容非空、≤1000 字、bvid 合法、有登录态

少一道都不发。`POST /api/write/preview` 先看「将发什么、闸过不过」，**绝不发送**。

**投稿（上传视频）没有实现**——要视频文件 + 封面 + 完整发布流程，审核也不可控，和「内容巡检」不是一回事。

**两条刻意的限制**：

- **界面上没有「发评论」按钮**：把对外发送做成一个一按就发的按钮，等于默认授权。
- **对话区改不了 `write.enabled`**：`write` 不在 LLM 的动作白名单里。手动 PATCH 可以，模型不行——
  一个 prompt 就能让软件开始往外说话，这比按钮更危险。

## 能力边界（发给别人时要说清）

- **B站源不登录也能用**：公开接口可用，**AI 字幕可能取不到**。要字幕得提供登录态，目前代码读的是鱼塘的 `~\.dsh\bili-duty\bili_credential.json`，别人机器上没有 → 属能力降级，不是故障。
- **判档/对话要 API key**：两种填法——① 在配置的 `chat.api_key` 里填（`/api/config` 读出来会打码成 `***`，不会明文回显）② 设环境变量 `DEEPSEEK_API_KEY`（查找顺序：环境变量 → 注册表 `HKCU\Environment`，所以 `setx` 之后不必重启）。判档和对话共用这一套。
- 只绑 `127.0.0.1`，不对外网开放。

## 已知隐患（下次重构时处理）

`_db_path()` 在 `__main__.py` / `mcp.py` / `pipeline.py` / `server.py` 里各写了一份（4 份），
`output.ledger` 为空或相对路径时会落到当前工作目录。本次用 `launcher.py` 的 `chdir` 兜住 exe 场景，
**没有顺手重构**——打包和重构混做，出问题分不清是谁引入的。

## 发版记录

**不再手写在 README 里**——每版的 `releases\vX.Y.Z\RELEASE.md` 由 `release.ps1` 自动生成，
`git tag -l` 看全部版本，`git show vX.Y.Z` 看那一版的打包工程状态。

- 打包环境：PyInstaller 6.22.3 / Python 3.10.11（**版本号不在文档里维护**，`git tag -l` 为准）
