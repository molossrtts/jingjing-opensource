# -*- coding: utf-8 -*-
"""判档：用**内置 API** 给每条内容打 1-3 档。

**为什么不在会话里判**：那是这条流水线最大的 token 支出。
走会话 = 每轮重发整段上下文；走 API = 只发这一条标题+摘要。

**为什么分档而不是打分**：这三档对应的是**三种不同处理**，不是「好/坏」。
分数会让人想「85 分和 80 分差在哪」，档位直接决定「写不写、写多长」。
"""
import json
import os
import urllib.request

TIERS = {
    3: "深度：有具体的人在干具体的事、有数据、有反面，值得写完整笔记",
    2: "值得看：有观点但缺证据，或老话题的新角度，写短笔记",
    1: "速览：只有标题价值，只进账本",
}

CLUSTERS = [
    "AI 实操", "技术工具", "写作", "医学健康", "命理易学",
    "哲学思想", "地理科普", "基层治理", "心理学", "健身武术",
    "生活", "社会时事", "经济学通识", "语言传播",
]

SYSTEM = """你是内容筛选助手。对给定的一条内容做两件事：

一、打档位：
3 = 深度（有具体的人在干具体的事、有数据、有反面；读完能改认知）
2 = 值得看（有观点但证据不足，或老话题的新角度）
1 = 速览（只有标题价值、资讯转载、营销软文、纯观点无干货）

二、归簇——**只能从下面这些里选一个，不许自造名字**：
""" + "、".join(CLUSTERS) + """

拿不准就选最接近的那个，不要新建分类。

只回一个 JSON，不要任何解释：
{"title_zh": "标题是外文时给中文译名；标题本来就是中文就留空字符串", "tier": 1|2|3,
 "why": "不超过20字的理由", "cluster": "上面某一个簇名"}

⚠️ **`title_zh` 必须出现**（2026-11-25 体检）：它是**第一个字段**，写成空字符串也行。
原来它排在 JSON 最后，实测有约 **27%** 的条目被模型整个省掉
（`tier`/`why` 都正常，就是没有 `title_zh`）—— 那批在界面上就是「英文标题没译名」。
**字段顺序在这里影响很大：模型倾向于省略末尾字段。**

**title_zh 的要求**（2026-11-23 加）：不是逐字直译，是**让中文读者一眼知道这是讲什么的**。
专有名词（Ruby、PyPy、DeepSeek）保留原文；产品名、人名照习惯译。标题本身没意义（导航页、
用户页、编辑记录）也留空——**别为了填而填**。"""


#: 永久笔记的提示词（2026-11-22 加）。
#: ⚠️ 关键不是「总结」，是**先让它自己过硬检验，过不了就不写**——
#: 否则每条内容都会产出「这篇文章讲了……」这种复述，永久笔记就退化成第二份摘要。
EVERGREEN = """你在帮人整理「永久笔记」——不是摘要，是**一条能复用的想法**。

硬检验（先过这一关，过不了就别写）：
**读到的人下次遇到具体问题时，能不能因为这条做出不同的选择？**
- 能 → 这是想法，值得留
- 不能（只是复述、资讯、榜单、营销、纯观点、无出处的「研究表明」）→ 不值得留

合格了就只回这个 JSON（不要任何解释）：
{"evergreen": true,
 "check": "下次遇到【什么具体情况】时，我会因此做出【什么不同的选择】",
 "title": "一句话概括，≤24 字，会当文件名，不要斜杠和冒号",
 "idea": "2-4 句，讲清机制或因果链——什么导致什么、在什么前提下成立",
 "links": ["能关联的已有主题词，最多 3 个，没有就空数组"]}

⚠️ **每个字段都必须出现**：`links` 没有就给 `[]`，`check` 想不出来就说明这条不合格，
把 `evergreen` 改成 `false`。
**`check` 排在第二位不是随便放的**（2026-11-25）：模型按顺序生成，**越靠后的字段越容易被省略**；
而 `check` 缺了这条笔记就作废（`_parse_evergreen` 会拒绝），提前它等于少浪费一次调用。

不合格就只回：
{"evergreen": false, "why": "一句话说清为什么不合格"}"""


def _parse_evergreen(obj):
    """把模型回的 JSON 校验成「能写进永久笔记」的结构。

    **单独抽出来是为了能纯测**——解析规则里全是判断（缺什么算不合格），
    藏在 `distill()` 里就只能靠真调模型才能验，那既慢又贵还不稳定。
    """
    if not isinstance(obj, dict) or not obj.get("evergreen"):
        why = ""
        if isinstance(obj, dict):
            why = str(obj.get("why") or "")
        return {"ok": False, "why": (why or "模型判定不合格")[:120]}
    title = str(obj.get("title") or "").strip()
    idea = str(obj.get("idea") or "").strip()
    check = str(obj.get("check") or "").strip()
    if not title or not idea:
        return {"ok": False, "why": "模型没给出 title/idea"}
    if not check:
        # **硬检验是这条笔记存在的理由**，缺了就退回普通笔记，不硬凑
        return {"ok": False, "why": "模型没给出硬检验（这条大概是复述）"}
    raw_links = obj.get("links")
    links = []
    if isinstance(raw_links, list):
        links = [str(x).strip() for x in raw_links if str(x).strip()][:3]
    return {"ok": True, "title": title[:60], "idea": idea[:800],
            "check": check[:300], "links": links}


def _urlopen_hard(req, timeout):
    """`urlopen` 但**一定会**在 `timeout` 秒内返回或抛异常。

    ⚠️ `urlopen(req, timeout=N)` 的 N 只覆盖 socket 读写 ——
    **DNS 解析、TCP 连接、TLS 握手都不归它管**（2026-11-24 实测：
    配了一个没开的代理时，单条判档能卡几分钟，调用方以为 30 秒就会放弃）。

    这里把请求放进 daemon 线程，主线程只等到点为止：
    到点就抛 `TimeoutError`，那个线程自己慢慢死（daemon，不阻塞进程退出）。
    """
    import threading as _th
    box = {}

    def _run():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                box["data"] = r.read()
        except Exception as e:
            box["err"] = e

    t = _th.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("请求超过 %s 秒没返回（DNS/连接/握手阶段卡住）" % timeout)
    if "err" in box:
        raise box["err"]
    return box["data"]


def _looks_chinese(text, threshold=0.3):
    """粗判「这段是不是中文为主」（2026-11-29 加）。

    为什么要它：`translate()` 的 prompt 是「把下面这段**外文**译成中文」——
    输入如果本来就是中文，模型会**反向翻成英文**（实测确认：
    「前阵子发现爱奇艺、网易云这些会员……」→ 被译成
    "Recently I noticed that memberships for iQIYI, NetEase Cloud Music…"）。

    判据用「CJK 字符占非空白字符的比例 > 0.3」——
    中文文本里夹英文术语（API、Node、GitHub）很常见，比例依然会远高于 0.3；
    而英文文本里即使有几个中文引号，也到不了这个比例。
    """
    t = "".join(str(text or "").split())
    if not t:
        return False
    cjk = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    return cjk / len(t) > threshold


class Judge:
    """判档器。**失败一律返回 None**——调用方按「没判出来」处理，不当成 1 档。"""

    def __init__(self, cfg, key=None):
        self.cfg = cfg or {}
        self.api = (self.cfg.get("api") or "deepseek").lower()
        self.model = self.cfg.get("model") or "deepseek-chat"
        # **自定义端点**（2026-11-26）：`api == "custom"` 时用它代替供应商字典。
        # 必须是完整的 OpenAI 兼容 chat/completions 地址。
        self.base_url = (self.cfg.get("base_url") or "").strip()

        # ⚠️ **这三个转换必须裹 try**（2026-11-26）：
        # 它们原来都是裸 `int(cfg.get(...))`，配置里写了非数字（手改 JSON 手滑、
        # 或者从别处拷了带引号的值）就会在**构造时**抛 ValueError ——
        # 而构造发生在 `judge_pending` 开头，**整轮判档直接崩**，
        # 报错还只是一句 `invalid literal for int()`，看不出是哪个字段。
        # 配置写坏不该让功能停摆：退回默认值继续跑（宁可保守，不要全死）。
        def _num(key_name, dflt, cast):
            try:
                return cast(self.cfg.get(key_name) or dflt)
            except Exception:
                return dflt

        self.max_tokens = _num("max_tokens", 200, int)
        # 思考强度：off / low / high / max。**空 = 不传这个参数**，用服务端默认。
        # 2026-11-22 实测：`api.deepseek.com/chat/completions` 直接认它，返回里带
        # `reasoning_content` 和 `completion_tokens_details.reasoning_tokens`。
        self.reasoning_effort = str(self.cfg.get("reasoning_effort") or "").strip().lower()
        self.timeout = _num("timeout", 30.0, float)
        self.enabled = bool(self.cfg.get("enabled", True))
        self.key = key or self._find_key()
        #: 本次运行累计的真实 token 用量（API 返回的 usage）。**不持久化**——
        #: 重启归零，够用来回答「上一轮/这次到底花了多少 token」。
        self.usage = {"prompt": 0, "completion": 0, "calls": 0}

    # ── key 查找：**配置里填的优先**，其次环境变量，再退注册表 ──
    def _find_key(self):
        # 界面上填的 key 必须对判档也生效——否则「填了却没用」是最难查的一类问题
        v = (self.cfg.get("api_key") or "").strip()
        if v:
            return v
        # 本地 Ollama 不需要 key，但不能让 available() 判成「没 key 不可用」
        if self.api == "ollama":
            return "ollama-local"
        # 自定义端点同理（2026-11-26）：本地网关 / 内网模型常常不校验 key。
        # 填了 base_url 就当成「配置完整」，给个占位值；真要 key 的用户会填 api_key
        # （上面那一句已经先返回了真 key）。
        if self.base_url:
            return "custom-endpoint"
        envs = {
            "deepseek": ("DEEPSEEK_API_KEY",),
            "zhipu": ("ZHIPU_API_KEY", "ZHIPUAI_API_KEY"),
            "openai": ("OPENAI_API_KEY",),
            "qwen": ("DASHSCOPE_API_KEY",),
        }
        for name in envs.get(self.api, ()):
            v = os.environ.get(name)
            if v:
                return v.strip()
        # Windows 上 setx 写的值，已运行进程读不到环境变量，要查注册表
        if os.name == "nt":
            try:
                import winreg
                for name in envs.get(self.api, ()):
                    try:
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                            v, _ = winreg.QueryValueEx(k, name)
                            if v:
                                return str(v).strip()
                    except Exception:
                        pass
            except Exception:
                pass
        return ""

    def _endpoint(self):
        # **自定义端点优先**（2026-11-26）：只要 `base_url` 有值，就不管 `api` 是什么。
        # 为什么这样：用户在界面填了地址，意图已经足够明确 —— 让他还要记得
        # 把 `api` 改成 `custom` 才能生效，就是又要他记两件事。
        if self.base_url:
            return self.base_url, self.model
        return {
            "deepseek": ("https://api.deepseek.com/chat/completions", "deepseek-chat"),
            "zhipu": ("https://open.bigmodel.cn/api/paas/v4/chat/completions", "glm-4-flash"),
            "openai": ("https://api.openai.com/v1/chat/completions", "gpt-4o-mini"),
            # 本地 Ollama：OpenAI 兼容接口，**不需要 key**
            "ollama": ("http://127.0.0.1:11434/v1/chat/completions", ""),
            "qwen": ("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                     "qwen-turbo"),
        }.get(self.api, ("https://api.deepseek.com/chat/completions", "deepseek-chat"))

    def available(self):
        return bool(self.enabled and self.key)

    def translate(self, text, max_tokens=800):
        """把一段外文译成中文。**失败返回空串，不抛**——翻译失败不该把整条弄丢。

        为什么单独一个方法：摘要翻译只在 3 档做（用户 2026-11-23 定的），
        不适合塞进判档那次调用（摘要 600 字，输出翻倍会显著加钱）。
        """
        if not self.available():
            return ""
        src = str(text or "").strip()
        if not src:
            return ""
        # **已经是中文就别翻**（2026-11-29 修）：
        # prompt 写的是「把外文译成中文」，给中文输入时模型会**反向翻成英文** ——
        # 实测：V2EX 的中文摘要被译成了英文，笔记里 `## 摘要` 是英文、
        # `<details>` 里反倒是中文原文，完全颠倒。
        # 摘要翻译要在「3 档」上做，而 3 档里中文源占相当比例，所以这不是边角情况。
        if _looks_chinese(src):
            return src
        url, default_model = self._endpoint()
        body = {
            "model": self.model or default_model,
            "messages": [{"role": "user", "content":
                          "把下面这段外文译成中文。要求：术语准确，保留原文的"
                          "数据、代码、专有名词；不要总结、不要增删内容；只输出译文。\n\n" + src}],
            "max_tokens": int(max_tokens or 800),
            "temperature": 0.2,
        }
        try:
            import urllib.request
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + (self.key or "")},
            )
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with op.open(req, timeout=90) as r:
                d = json.loads(r.read().decode("utf-8"))
            return str(d["choices"][0]["message"]["content"] or "").strip()
        except Exception:
            return ""

    def _system(self):
        """拼出这次的 system prompt：内置标准 + **用户在设置里写的额外要求**。

        为什么只插在「打档位」之后、归簇之前：
          · 用户的判据是**改档位定义**的（受众面、详情、链接…）
          · **JSON 输出格式必须原样保留**，那是解析的契约，改了就全乱
        所以用「二、归簇」当分界点，把自定义内容插在它前面。
        """
        extra = str((self.cfg or {}).get("standard") or "").strip()
        if not extra:
            return SYSTEM
        marker = "二、归簇"
        if marker not in SYSTEM:
            return SYSTEM + "\n\n**额外评级要求**：\n" + extra
        head, tail = SYSTEM.split(marker, 1)
        return (head.rstrip()
                + "\n\n**额外评级要求（优先于上面的档位定义）**：\n"
                + extra
                + "\n\n" + marker + tail)

    def judge(self, item):
        """→ (tier, why, cluster)。判不出来时 tier 为 None、cluster 为空串。**永不抛**。"""
        if not self.available():
            return None, "no key", ""

        self.last_title_zh = ""   # 每条开头清空，避免上一条的译文串过来
        url, default_model = self._endpoint()
        body = {
            "model": self.model or default_model,
            "messages": [
                {"role": "system", "content": self._system()},
                {"role": "user", "content": self._user_text(item)},
            ],
            "max_tokens": self.max_tokens,
            "temperature": float(self.cfg.get("temperature")
                                 if self.cfg.get("temperature") is not None else 0.2),
            "response_format": {"type": "json_object"},
        }
        # 只在配了的时候传——不传就是服务端默认，别硬塞一个值改变原有行为
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + self.key},
                method="POST")
            # 用带硬超时的版本（见文件顶部 _urlopen_hard 的说明）
            data = json.loads(_urlopen_hard(req, self.timeout).decode("utf-8", "replace"))
            # 真实用量从响应里读，不靠估算——这是唯一能对账的数字
            u = data.get("usage") or {}
            self.usage["prompt"] += int(u.get("prompt_tokens") or 0)
            self.usage["completion"] += int(u.get("completion_tokens") or 0)
            self.usage["calls"] += 1
            txt = data["choices"][0]["message"]["content"]
            obj = json.loads(txt)
            tier = int(obj.get("tier"))
            if tier not in (1, 2, 3):
                return None, "bad tier %r" % tier, ""
            # ⚠️ **自造的簇名一律不信**：模型偶尔会拼一个"技术工具(默认五组关键词)"
            # 这种变体出来，落成目录就是第二个「技术工具」——统计和目录会双分裂。
            cl = str(obj.get("cluster") or "").strip()
            if cl not in CLUSTERS:
                cl = ""
            # title_zh 只在「非空且确实不同于原标题」时才有意义（2026-11-23）
            tz = str(obj.get("title_zh") or "").strip()
            try:
                self.last_title_zh = tz[:200]
            except Exception:
                pass
            return tier, str(obj.get("why") or "")[:60], cl
        except Exception as e:
            # ⚠️ 必须返回 **3 个**（tier, why, cluster）：调用方是
            # `tier, why, cluster = j.judge(it)`。少一个会抛 ValueError，
            # 把真实异常（网络/超时/鉴权）盖成「not enough values to unpack」，
            # 排查时完全看不出是模型调用失败（2026-11-23 实测踩到）。
            return None, "%s: %s" % (type(e).__name__, str(e)[:80]), ""

    def distill(self, item, tier=3, why="", cluster=""):
        """从一条内容里提炼「一条可复用的想法」→ 永久笔记。

        返回 `{"ok": bool, "title"/"idea"/"check"/"links"}` 或 `{"ok": False, "why": ...}`。
        **永不抛异常**——提炼失败不能影响主流程（抓取和写笔记才是正事）。

        ⚠️ 和 `judge()` 的区别：`judge` 是**判它值不值**，`distill` 是**把它变成能复用的东西**。
        两件事分两次调用，因为混在一个 prompt 里模型会两边都做得敷衍。
        """
        if not self.available():
            return {"ok": False, "why": "no key"}
        if item is None:
            return {"ok": False, "why": "no item"}
        # ⚠️ **不要在这里清 `last_title_zh`**（2026-11-26 修）：
        # 它原来写的是 `self.last_title_zh = ""`，理由是「避免上一条的译文串过来」——
        # 但 `distill` **根本不用这个字段**（它只提炼 content）。
        # 而 `judge_pending` 的流程是：judge() → 写笔记 → **distill()** → record()，
        # 于是「写笔记时有值、记账时被清空」→ 笔记是中文标题、账本是空的。
        # `judge()` 自己每条开头会清（judge.py 里另一处），
        # 那边才是该清的地方 —— **清状态要清在「开始用它之前」，不是「用完它之后」。**
        url, default_model = self._endpoint()
        body = {
            "model": self.model or default_model,
            "messages": [
                {"role": "system", "content": EVERGREEN},
                {"role": "user", "content": self._user_text(item)},
            ],
            "max_tokens": max(int(self.max_tokens or 200), 600),
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
        }
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + self.key},
                method="POST")
            # 用带硬超时的版本（见文件顶部 _urlopen_hard 的说明）
            data = json.loads(_urlopen_hard(req, self.timeout).decode("utf-8", "replace"))
            u = data.get("usage") or {}
            self.usage["prompt"] += int(u.get("prompt_tokens") or 0)
            self.usage["completion"] += int(u.get("completion_tokens") or 0)
            self.usage["calls"] += 1
            obj = json.loads(data["choices"][0]["message"]["content"])
        except Exception as e:
            return {"ok": False, "why": "%s: %s" % (type(e).__name__, str(e)[:80])}
        return _parse_evergreen(obj)

    @staticmethod
    def _user_text(item):
        """**只发这一条**。不拼历史、不拼别的条目——这是省 token 的关键。"""
        parts = ["标题：" + item.title]
        if item.summary:
            parts.append("摘要：" + item.summary[:400])
        if item.url:
            parts.append("链接：" + item.url)
        return "\n".join(parts)
