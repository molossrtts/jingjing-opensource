# -*- coding: utf-8 -*-
"""配置：全部从 JSON 读，**加数据源不用改代码**。

配置分两层，优先级从高到低：

    <工作区>/tools/patrol.config.json       ← 用户改的（不进版本库）
    <本包>/default.config.json              ← 兜底默认值

「数据源可自己添加」就落在 `sources` 数组上——加一条配置就是一个新源。
"""
import io
import json
import os
import shutil
import sys
import time

# 打包成 exe（PyInstaller）后 __file__ 落在 _MEIPASS 临时目录，
# 配置和账本必须跟着 exe 走，不能跟着临时目录走——否则用户改了配置重启就没了。
if getattr(sys, "frozen", False):
    ROOT = os.path.dirname(os.path.abspath(sys.executable))   # exe 所在目录
    HERE = getattr(sys, "_MEIPASS", ROOT)                     # 打进包里的资源
    PKG_PARENT = ROOT                                         # exe：配置和它并排
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
    ROOT = os.path.dirname(os.path.dirname(HERE))          # tools/patrol → 工作区
    # **配置和包并排**（2026-11-27 修，为开源）
    #
    # 原来 `USER_FILE` 写的是 `ROOT/tools/patrol.config.json` —— 它假设了
    # `<workspace>/tools/patrol/` 这个目录结构。而 `git clone` 下来通常是
    # `<任意>/patrol/`，于是推导出的 ROOT 是「clone 目录的父目录」，
    # 配置就被写到了 `<clone 的父>/tools/patrol.config.json` —— 一个不存在的地方。
    #
    # 改成只用「包的父目录」：不管上层叫什么，配置都和包放在一起。
    PKG_PARENT = os.path.dirname(HERE)
# ⚠️ **`ROOT` 现在没有消费方了**（2026-11-27）：配置、ledger、db、judge-usage
#    全部改用 `PKG_PARENT`。它只在 exe 分支里作为 `HERE` 的兜底值有意义。
#    别再拿它拼路径 —— 想找「和包放在一起的东西」用 `PKG_PARENT`。
DEFAULT_FILE = os.path.join(HERE, "default.config.json")
USER_FILE = os.path.join(PKG_PARENT, "patrol.config.json")

DEFAULTS = {
    "sources": [],
    "output": {
        # 笔记落哪个库：**留空 = 只写账本，不写笔记库**
        "notes_root": "",
        # **每一档写成什么样**（2026-11-22 用户要求「哪一级写到什么详细程度要有」）：
        #   skip   = 这一档不写笔记
        #   brief  = 只记一行（是什么、在哪、为什么）——适合「攒索引」
        #   detail = 摘要独立成节；3 分再多留「要点 / 我的判断」空位
        # ⚠️ 老配置这里是**字符串**（"detail"/"brief"），仍然能读：
        # 那种情况下走「judge.min_tier 当门槛 + 一个值管所有档」的老逻辑。
        "note_mode": {"1": "skip", "2": "detail", "3": "detail"},
        # 笔记是否按簇分目录：true = 话题/20260101 标题.md；false = 全平铺在 notes_root 下
        "note_by_cluster": True,
        # **笔记阅览器**（2026-11-24 用户：「希望可以配置阅览器且可以调整优先级」）。
        # 数组顺序 = 优先级，打开笔记时按顺序找第一个能用的。
        #   kind = "obsidian" → obsidian://open?...（需要路径在某个 vault 里）
        #   kind = "system"   → 系统默认程序（永远可用，兜底）
        #   kind = "command"  → 跑 command 里的命令，{path} 会被替换成真实路径
        "viewers": [
            {"name": "Obsidian", "kind": "obsidian", "enabled": True},
            {"name": "系统默认", "kind": "system", "enabled": True},
        ],
        # 写盘失败时的备用目录（2026-11-22 加）。
        # 为什么要它：某些环境下 exe 写不进 notes_root（实测 PermissionError，
        # 同一目录 python 版却能写，根因未查清）。**与其整轮白跑，不如落到这里**。
        # ⚠️ **不能用它掩盖问题**——降级会写日志、日报顶上会标出来。
        # 留空 = 不降级（失败就是失败，报错给人看）。
        "fallback_root": "",
        # 把 B站 视频下到本地。开关之外还有两道筛子（见下两个字段），
        # 单个文件大小受 limits.max_download_mb 限制，非 B站 内容跳过。
        "download_video": False,
        # 只下评分 ≥ N 的内容（**这是唯一的下载门槛**）。
        # ⚠️ 曾经还有一个「最低评分」`judge.min_tier` 当兜底（0 = 沿用），
        # 但新格式下它已经不参与写笔记，两个门槛功能重叠 → 2026-11-22 删掉那个 UI，
        # 默认值改成 2。`0 = 沿用 judge.min_tier` 仍兼容老配置。
        "video_min_tier": 2,
        # 只下这些方向的视频（填 direction_pool 里的 name）；**空数组 = 不限方向**。
        # 匹配是模糊的：cluster 里含方向名、或方向名含 cluster，都算命中。
        "video_dirs": [],
        # 视频落哪：留空 = notes_root/_videos
        "video_root": "",
        # ── 永久笔记（2026-11-22 加）──
        # 「一条能复用的想法」，不是摘要。落 notes_root/_永久笔记/。
        # ⚠️ **默认关**：这一步要**额外调一次模型**，全开会让每轮判档成本翻倍，
        # 而大部分抓来的内容本来就不值得留成想法（模型会自己拒绝）。
        "evergreen": False,
        # 只对几档以上做提炼（1 档是速览，压根不用看第二遍）
        "evergreen_min_tier": 3,
        # ── 巡检日报（2026-11-22 加）──
        # 「不用会话提醒」最直接的一环：软件自己把昨天的事写成一份东西。
        "daily_report": True,
        # 落到哪：留空 = notes_root/_日报；两个都空就不生成（和写笔记同规矩）
        "report_root": "",
        # 每天几点之后才生成（auto 每 N 分钟醒一次，没有「早上 7 点」这个概念，
        # 所以靠「过点了 + 昨天那份还没写过」来判断，幂等）
        "report_hour": 7,
        "ledger": os.path.join(PKG_PARENT, "tmp", "patrol-ledger.jsonl"),
        # ⚠️ `queue` 路径 2026-11-26 删掉了：早期用 jsonl 文件存队列，后来改成 SQLite，
        # 这个字段**没有任何代码读它**（代码里的 `stat["queue"]` 是**队列条数**，同名不同义）。
        # 上一轮只删了用户 config.json 里的，**DEFAULTS 里这份没删** ——
        # 于是任何一次 `save()`（写 `_merge(DEFAULTS, user)`）都会把它写回去。
        # **这是回归检查抓到的**：`output.queue 没回来` 那一项变红。
    },
    "llm": {
        # **总体模型**：判档和对话默认都用它，界面上也只在对话框右下角选一次。
        # ⚠️ 老配置里 `judge.model` / `chat.model` 如果填了**仍然优先**（向后兼容）——
        # 直接改语义会让那些配置「突然不生效」。
        "api": "deepseek",
        "model": "deepseek-chat",
        "api_key": "",
        # **自定义端点**（2026-11-26 加）：填了它、且 `api = "custom"` 时用它代替
        # 供应商字典。这样 token 中转站 / 自建代理 / 局域网网关 / 公司内网模型都能接。
        # 必须是完整的 chat/completions 地址（OpenAI 兼容），例如
        #   http://192.168.1.9:8000/v1/chat/completions
        # 留空 = 用 `api` 对应的内置供应商。
        "base_url": "",
    },
    "judge": {
        # 内置 API 判档：不走会话，不依赖 DSH
        "enabled": True,
        # ⚠️ api / model **默认留空，留空才走顶层 llm**（见 llm_for）。
        # 这里如果写死 "deepseek-chat"，llm_for 的「块优先」会让顶层 llm 永远不生效
        # —— 界面上右下角换模型就白换了。2026-11-21 差点这么错。
        "api_key": "",          # 与 chat.api_key 二选一，填了优先于环境变量
        "max_tokens": 200,
        # **思考强度**：off / low / high / max。空 = 不传，用服务端默认。
        # 2026-11-22 实测 `api.deepseek.com` 认这个参数（返回带 reasoning_content）。
        # ⚠️ 开了它 token 会多花——思考过程也算钱，`max_tokens` 要给够，否则答案被截断。
        "reasoning_effort": "",
        # 判档的温度。**写死过 0.2**（2026-11-22 之前），现在可配——
        # 界面上它和 max_tokens 一起被打包成「强度」下拉（省 / 标准 / 全力）。
        "temperature": 0.2,
        "timeout": 30,
        # **判档的整轮时间预算**（秒）。`pipeline.py` 用它限制「一轮判多久」，
        # 超了就提前收工、把剩下的留给下一轮。
        # 2026-11-27 加进 DEFAULTS：`pipeline.py` 里一直有兜底 180，但字段不在默认配置里，
        # 新用户根本不知道有这个可调项（界面上也没有）。
        "total_budget_seconds": 180,
        # ⚠️ **只给老配置用**：`output.note_mode` 还是字符串（一个值管所有档）时，
        # 它才当「写笔记的门槛」。新格式（note_mode 是 dict，每档自己说写不写）下
        # 它**不参与写笔记**，界面上也已删掉这个入口（2026-11-22 用户：「和笔记的设置不是重复了吗」）。
        # 保留字段是为了老配置文件还能读。
        "min_tier": 2,
        # 自定义评级标准（2026-11-22）：写进去就**追加到内置档位定义之后**，
        # 用来加「受众面 / 详情度 / 有没有链接」这类你关心的判据。
        # 留空 = 只用内置标准。⚠️ 别写「凡是 X 就 Y」的硬规则——
        # 实测过：加硬清单会让模型机械套规则、不再读内容（10 条样本 8/10 → 7/10）。
        "standard": "",
    },
    "chat": {
        # 内置对话框：给「其他用户」用的。key 填这里，或走环境变量（与 judge 同一套查找）
        "enabled": True,
        # api / model 同样默认留空 → 走顶层 llm
        "api_key": "",          # 留空 → 环境变量 DEEPSEEK_API_KEY / 注册表
        # **额外要求**，拼在系统提示末尾。系统提示本身是「配置管理助手」那套（带配置摘要
        # 和 JSON 动作格式），这里只加口味，不能覆盖它——覆盖了对话就没法改配置了。
        "system": "",
        "max_tokens": 800,
        # 0.2 = 稳、少发挥。调高更自由，但也更容易乱改配置（它输出的是要执行的 JSON）。
        "temperature": 0.2,
        "timeout": 60,
    },
    "write": {
        # 写操作（评论）：**默认关**，每次还要请求体里 confirm:true。
        # 三道闸少一道都不发——发出去收不回来。
        # 投稿（上传视频）没实现：要视频文件+封面+审核，与「内容巡检」不是一回事。
        "enabled": False,
        # 发到哪个平台。**目前只实现了 bilibili**——知乎 / 微博 / YouTube 都没有
        # 开放的评论 API，只能模拟浏览器，那不是「零依赖内核」该干的事。
        # 留这个字段是为了以后加平台时不用改配置结构。
        "platform": "bilibili",
        # 单条长度上限。B站 本身限 1000，这里默认压低到 200——
        # 短评论更像人发的，也不容易被判刷屏。
        "max_chars": 200,
        # 每天最多发几条。**0 = 不限**。默认 5，防手滑也防风控。
        "max_per_day": 5,
        # 自动在评论末尾附上原文链接（B站 评论带链接有时会被折叠，默认关）。
        "append_url": False,
        # 前端"发之前再问一次"。**API 层的 confirm:true 是硬要求**，这个只控制界面弹不弹。
        # 登录态：浏览器里复制的那整串 Cookie（SESSDATA=…; bili_jct=…; …）。
        # 2026-11-22 加：鱼塘插件卸载后 `~/.dsh/bili-duty/bili_credential.json`
        # 一起没了，写评论永远「没有登录态」。填了这里就不依赖那个文件。
        # ⚠️ 这是**凭据**，会明文存在 patrol.config.json 里——别把这文件发给别人。
        "cookie": "",
    },
    "fetch": {
        "timeout": 25,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) patrol/0.1",
        "retries": 2,
        # 一轮抓取的总预算（秒）。超了就把**已经抓到的**返回，没回来的记成「超预算跳过」。
        # 为什么需要（2026-11-22 实测）：22 个源只要有一个卡在 DNS 或半开连接上，
        # `urlopen` 的 timeout 是 socket 级的、**不覆盖 DNS 解析**，于是一路等——
        # 表现为「点抓取 53 分钟没产出、CPU 只用 5 秒」。有预算，最坏只是少抓几个源。
        "total_budget_seconds": 180,
        # 代理：留空 = 直连。填了之后所有外网请求走它，**本地地址自动直连**
        # （http://127.0.0.1:10808 这种；国外源不填这个会 getaddrinfo failed）
        "proxy": "",
        # 抓取方向：每个关键词 = 一路额外的搜索（用已有的 bili 搜索源做模板）
        # 界面上可以随时加/删，空 = 只跑配置里的源
        "directions": [],
        # 方向池：从原来的「多来源巡检」搬过来的方向 + 各方向实测有效的关键词。
        # level 分三级（对应原来的主池/候选池/观察池）：
        #   main      = 主池，正常轮转
        #   candidate = 候选池，试用中
        #   observe   = 观察池，不跑（连续零产出被降级的）
        # weight = 权重（原池里的「占几槽」）：心理和技术工具各占 2 槽，其余 1。
        #   栏内按它降序排，界面上点「×N」可以调。
        "direction_pool": [
            {"name": "心理", "keywords": ["彭凯平", "卡尼曼 噪音"], "level": "main", "weight": 2},
            {"name": "技术工具", "keywords": ["DSH 插件", "dsh 教程"], "level": "main", "weight": 2},
            {"name": "医学健康", "keywords": ["科普 辟谣", "营养 误区"], "level": "main", "weight": 1},
            {"name": "社会时事", "keywords": ["社区治理", "网格员"], "level": "main", "weight": 1},
            {"name": "经济学通识", "keywords": ["曼昆 经济学原理", "经济史 案例"], "level": "main", "weight": 1},
            {"name": "命理易学", "keywords": ["滴天髓 子平真诠 讲解"], "level": "main", "weight": 1},
            {"name": "写作", "keywords": ["视频脚本 叙事结构"], "level": "main", "weight": 1},
            {"name": "语言传播", "keywords": ["探索涛", "传播学 舆论"], "level": "main", "weight": 1},
            {"name": "健身武术", "keywords": ["卧推 深蹲 硬拉 要点"], "level": "main", "weight": 1},
            {"name": "地理科普", "keywords": ["地理科普 为什么"], "level": "main", "weight": 1},
            {"name": "基层治理", "keywords": ["社区治理", "网格员"], "level": "main", "weight": 1},
            {"name": "哲学思想", "keywords": ["王德峰", "陈嘉映", "项飙"], "level": "main", "weight": 1},
            {"name": "AI 实操", "keywords": ["AI 实操", "本地部署 大模型"], "level": "main", "weight": 1},
            {"name": "军事政策", "keywords": ["军事 历史 战例 复盘"], "level": "observe", "weight": 1},
            {"name": "职场管理", "keywords": ["宏哥说管理"], "level": "observe", "weight": 1},
        ],
        # 淘汰策略：界面上可改，自动跑时按这个决定「谁降级、谁转正」
        "pool_rules": {
            "demote_after_zero": 3,    # 连续几轮零产出 → 降到观察池
            "retire_after_zero": 5,    # 观察池连续几次尝试仍 0 → 停用
            "promote_after_ok": 2,     # 候选池产出几篇 → 转正
        },
        # 池子驱动抓取（2026-11-22 加）：让**算出来的池子**真的决定抓什么。
        # 关掉就回到老行为——只抓 `directions` 里手选的那几个。
        # ⚠️ 没有这一项的话，方向池升降级算得再准也不影响抓取，等于白算。
        "auto_dirs_pool": True,
        # 一轮最多从主池补几个方向（手选的另算，不占这个额度）
        "auto_dirs_max": 5,
        # 每个方向一轮取几个关键词（池里 keywords 常有 2 个，全搜会让一轮翻倍）
        "auto_dirs_keywords_per": 1,
        # 来源配额自动调整（2026-11-22 加）：旧流程第八节的另一半，同样是靠人执行的。
        # 产出率高的源多抓点、没货的少抓点、长期没货的停用。
        # ⚠️ **必须带冷却**：不然「加成 → 产出率被摊薄 → 又降 → 又加」会来回震荡。
        "source_rules": {
            "boost_rate": 0.2,             # 产出率 ≥ 这个 → 配额 ×1.5
            "halve_rate": 0.05,            # 产出率 < 这个 → 配额 ÷2
            "boost_after_runs": 5,         # 至少跑这么多轮才允许加成（一轮蒙中不算）
            "halve_after_runs": 10,
            "retire_after_zero_runs": 10,  # 连续这么多轮零产出 → 停用
            "cooldown_hours": 24,          # 两次调整至少隔这么久
            "max_quota": 10,
        },
        # 连续失败的源先冷却（2026-11-26 加）。
        # 起因：`B站·大肥鱼尾巴软乎乎` 连续回 `code=-352 风控校验失败` / `HTTP 412`，
        # 而 auto 每 16 分钟撞一次 —— **越撞越严，24 次一次没成**，V2EX 同理（49 次）。
        # 冷却只影响**自动跑**；用户手动点「抓」不受限（他点就是想试）。
        # **设 0 = 关闭冷却**（照常每轮都试）。
        "cooldown_after_fails": 6,     # 连续失败这么多轮 → 进冷却
        "cooldown_hours": 6,           # 冷却时长（最近一次失败在这个时间内才跳过）
        # 并发抓几个源（2026-11-26 加，原来硬编码 8）。
        # 20 个源 8 并发 = 3 批 × 最坏 30 秒 = 90 秒，而整轮预算 60 秒 →
        # **总有 8 个源排不上队**，报「超时未返回」。12 个位 = 2 批，装得下。
        "concurrency": 12,
    },
    "asr": {
        # 转写默认关（重活：下载 + 解码 + 转写，一条几十秒到几分钟）
        "enabled": False,
        # ⚠️ 原来还有个 "engine": "faster-whisper"，但**没有任何代码读它**
        # （引擎是 asr.py 里按档位现选的）——2026-11-22 自查时删掉，别留着骗人。
        # **转写走哪**（2026-11-22 加）：
        #   local = 本机 faster-whisper（免费、占 GPU；需装包 + ffmpeg）
        #   api   = 云端（OpenAI 兼容的 /v1/audio/transcriptions，按分钟计费）
        "engine": "local",
        # 本机模式：faster-whisper 装在哪。**默认 D 盘**——用户要求软件不装 C 盘，
        # 配了它就会加进子进程的 PYTHONPATH，系统 python 里没装也能跑。
        "pylibs": "D:\\models\\pylibs",
        # whisper 模型目录。**留空 = 让 faster-whisper 去 HuggingFace 现下**；
        # 没外网的机器会报 `LocalEntryNotFoundError: getaddrinfo failed`，
        # 而且那个错误曾被吞成「空转写」（2026-11-22 连踩两层才看到）。
        # 模型已经在本地的机器必须填这里。
        "models_dir": "",
        # 转写门槛（2026-11-22）：**只有评分 >= 这个值的内容才转写**。
        # 用户原话「也只有有价值的才转写」——medium 是 1.3 倍实时，
        # 全转会把一轮拖到几十分钟，而且大多数 1 分内容不值得。
        # 0 = 不设门槛（凡是抓到的都转，慎用）。
        "min_tier": 3,
        # 云端模式（engine=api 时才用）
        "api": {
            # 任何 OpenAI 兼容的转写网关都行。硅基流动有免费的 SenseVoice：
            #   base_url = https://api.siliconflow.cn/v1
            #   model    = FunAudioLLM/SenseVoiceSmall
            "base_url": "https://api.siliconflow.cn/v1",
            "key": "",
            "model": "FunAudioLLM/SenseVoiceSmall",
            "timeout": 120,
        },
        # 档位跟随主系统 voice-mode 的三档：auto=显卡优先 / cpu=仅 CPU / sensevoice=未接入
        "gear": "auto",
        # 模型名：**留空 = 按档位自动选**（auto 用 medium 更准、cpu 用 small 更省）。
        # 填了就按填的来：tiny / base / small / medium / large-v3 都行。
        "model": "",
        "device": "",           # ""=先试 cuda 失败退 cpu；"cpu"=强制 CPU；"cuda"=强制 GPU
        "python": "",           # 跑转写的解释器；留空 = 当前进程（exe 里没装就降级）
        "script": "",           # 外部转写脚本；留空 = 内置 -c 调 faster_whisper
        "timeout": 600,         # 单条超时（秒）
        "max_seconds": 900,     # 只转前 N 秒，防超长视频
        "max_per_run": 3,       # 一轮最多转几条（重活，别把整批拖死）
        "ffmpeg": "",           # 留空 = 从 PATH 找
        "cache_dir": "",        # 留空 = 账本同级 asr-cache/
    },
    "auto": {
        # 自动跑：默认关（会花钱、会对外抓取，不能默认开）
        "enabled": False,
        "interval_minutes": 30,   # 每多少分钟跑一轮（抓取 + 判档）
        "max_per_day": 24,        # 每天最多跑几次（按自然日，不重置）
        # 只在指定时段内自动跑（2026-11-23 加）。格式 `HH:MM-HH:MM`，**空 = 全天**。
        # 支持跨夜：`22:00-07:00` 表示晚 10 点到早 7 点。
        # 为什么需要它：夜里跑出来的内容没人看，白天才开始看——夜里空转既费钱又占队列。
        "window": "",
    },
    "limits": {
        # 一轮最多评几条。**这也是「自动跑」每轮的花钱上限**（每条约一次 API 调用）。
        "max_items_per_run": 30,
        # 单个下载文件的大小上限（MB）。超了这条就跳过，不下载。
        "max_download_mb": 200,
        # 队列上限。超了把**最旧的**挤出去——队列是待处理工作台，不是归档；
        # 堆到几万条只会让「一轮 30 条」永远追不上。0 = 不限。
        "max_queue": 500,
    },
}


def _read_json(path):
    """读 JSON。**用 utf-8-sig**——PowerShell 写的文件会带 BOM，
    用普通 utf-8 读会抛异常，然后静默回退成默认值（踩过一次）。"""
    try:
        with io.open(path, encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return None


def _merge(base, over):
    """深合并：over 覆盖 base，字典递归、列表整体替换。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


#: 老的方向池没有 level 字段（那时还没分栏），按名字补——不然全被归进主池。
#: ⚠️ 用「包含」匹配：老条目名字带后缀（「军事政策（已降级）」），精确比对上会漏。
_POOL_OBSERVE = ("军事政策", "职场管理")


def _normalize(cfg):
    """把老配置补齐到当前结构。**只补不删，幂等。**"""
    fc = cfg.get("fetch") or {}
    for d in (fc.get("direction_pool") or []):
        if not isinstance(d, dict):
            continue
        nm = str(d.get("name") or "")
        if "level" not in d:
            hit = any(o in nm for o in _POOL_OBSERVE)
            d["level"] = "observe" if hit else "main"
        if "weight" not in d:
            # 老池子里的「占几槽」：心理和技术工具各占 2 槽，其余 1
            d["weight"] = 2 if ("心理" in nm or "技术工具" in nm) else 1
    return cfg


#: 进程级「用哪份配置」的覆盖（2026-11-22 加）。
#: **为什么需要它**：`--config` 原来是 CLI 各命令各自 `C.load(a.config)` 用的，
#: 但 `serve` 内部有几十处 `C.load()`（HTTP 处理线程里），没法一层层传。
#: 而且 `cmd_serve` 当时**根本没接这个参数**——表现为「exe 用 --config 启动，读的还是 exe 旁边的配置」。
_USER_FILE = None


def set_user_file(path):
    """让本进程后续所有 `load()` / `save()` 都用这份配置。"""
    global _USER_FILE
    _USER_FILE = (str(path) if path else None)


def user_file():
    return _USER_FILE or USER_FILE


def load(path=None):
    """读配置 → dict。缺失文件回退默认值；**文件在但读坏了一定先留证据**。"""
    cfg = _merge(DEFAULTS, _read_json(DEFAULT_FILE) or {})
    user = path or user_file()
    # **显式传了 path 但文件不存在 → 直接报错**（2026-11-26 修）：
    # 原来一律静默回退到默认配置，于是 `--config D:\不存在.json stats`
    # 照样输出正常数据 —— **用户以为在用 A 配置、实际用的是 DEFAULTS**。
    # 这和「降级悄悄换地方」是同一类问题：行为变了，但没有任何提示。
    #
    # 注意区分：**不传 path**（用默认位置）时文件不存在是**正常**的（首次运行），
    # 那条路继续静默回退。只有「用户明确指名一个文件、而它不在」才是错误。
    if path and not os.path.exists(user):
        raise FileNotFoundError(
            "配置文件不存在：%s（确认路径；想用默认配置就去掉 --config）" % user)
    raw = _read_json(user)
    if raw is None and os.path.exists(user):
        # 文件在、但解析不出来：**先备份一份再回退**。
        # 静默回退会让下一次 save 把整份配置写成默认值（2026-11-22 踩过）。
        try:
            shutil.copy2(user, user + ".bad-" + time.strftime("%Y%m%d-%H%M%S"))
        except Exception:
            pass
        raw = None
    return _normalize(_merge(cfg, raw or {}))


def save(cfg, path=None):
    """写回用户配置。**只写用户层**，默认值不动。

    ⚠️ **必须原子写**（2026-11-22 踩了大坑）：
    原来是 `open(p, "w")` 直接覆盖。写到一半时如果另一个请求调 `load()`，
    `_read_json` 读到**半个 JSON** → 解析异常 → 返回 `None` → `load()` 回退成
    **DEFAULTS** → 那个请求下次 `save()` 就把**整份配置重置成默认值**。

    表现就是「`asr.enabled` 莫名变回 false、`asr.model` 变空、而且偶发」——
    排查了好几轮才定位到这里。

    做法：写 `.tmp` 再 `os.replace`（Windows 上同盘 replace 是原子的）——
    读的人要么看到旧文件、要么看到新文件，永远看不到半个。
    """
    p = path or user_file()
    tmp = p + ".tmp"
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False


_LEGACY_API = "deepseek"
_LEGACY_MODEL = "deepseek-chat"


def llm_for(cfg, block="judge"):
    """某个块实际用的 LLM 配置：**块内字段优先，缺的用顶层 `llm` 兜底**。

    为什么是「块优先」而不是「统一读 llm」：老配置里 `judge.model` / `chat.model`
    已经有值，直接改语义会让它们「突然不生效」。**向后兼容比统一更重要**。

    ⚠️ 但有个坑：早年 `save()` 会把 DEFAULTS 一起写进用户文件，所以几乎每份老配置里
    都有 `judge.model = "deepseek-chat"` —— 那是**默认值落盘**，不是用户选的。
    如果照「块优先」照办，界面上换模型就永远不生效。
    所以：**块值等于历史默认值（deepseek / deepseek-chat）时，视为「没配」，让 llm 说了算**。
    """
    b = dict((cfg or {}).get(block) or {})
    llm = (cfg or {}).get("llm") or {}
    # `base_url` 一起搬（2026-11-26）：它只在 `api == "custom"` 时有意义，
    # 但必须能从顶层 `llm` 传到 `judge` / `chat` 块，否则界面上填了不生效。
    for k in ("api", "model", "api_key", "base_url"):
        cur = b.get(k)
        legacy_default = ((k == "model" and cur == _LEGACY_MODEL)
                          or (k == "api" and cur == _LEGACY_API))
        if (not cur or legacy_default) and llm.get(k):
            b[k] = llm[k]
    return b


def ensure_user_file():
    """首次运行时把一份带注释的示例写出来，方便用户照着加源。"""
    if os.path.exists(USER_FILE):
        return False
    # **示例的 sources 直接取 `default.config.json`**（2026-11-27 修）
    #
    # 原来硬编码 2 个（GitHub Trending + 少数派 quota=1）。而 `save()` 写的是
    # `_merge(DEFAULTS, sample)` —— **`DEFAULTS["sources"]` 是 `[]`**，
    # 所以 user 文件里会落一个 `"sources": [...]`；一轮 `load()` 之后
    # **user 的数组把 default 的 7 个整体覆盖掉** → 用户 init 完反而从 7 个降到 2 个。
    #
    # 更糟的是那 2 个里有一个（GitHub Trending）当前是**被自动停用**的状态。
    _dflt = _read_json(DEFAULT_FILE) or {}
    sample = {
        "sources": _dflt.get("sources") or [],
        "output": {"notes_root": ""},
    }
    return save(sample)
