# -*- coding: utf-8 -*-
"""B站 数据源 —— 搜索 / 字幕 / 视频详情。

**零第三方依赖**：用 urllib 直调公开接口，不引 `bilibili_api`。
代价是 **wbi 签名要自己实现**（B站 2023 年后的防爬），约 40 行。

配置示例：

```json
{
  "name": "B站·搜索",
  "type": "bili",
  "mode": "search",
  "keyword": "缺氧 攻略",
  "order": "pubdate",          // totalrank / click / pubdate / dm
  "days": 7,                   // 只看最近 N 天发的
  "quota": 3,
  "with_subtitle": true        // 取字幕喂给 judge（慢，但判得准）
}
```

`mode` 两种：
- `search` —— 按关键词搜
- `up` —— 按 UP 主 mid 拉他最近发的

**风控经验全部抄自鱼塘**（`~/.dsh/bili-duty/mcp_server.py`，用真金白银换的）：
- `-412` 是风控，**不能吞成「0 条结果」**
- **翻页间隔 ≥0.4s**
- **每一条单独 try**，一条失败不能打断整批
- **整页没命中就停**，别白烧额度
"""
import hashlib
import json
import os
import re
import time
import urllib.parse

from .base import Item, Source, SourceError, register

# ── wbi 签名（B站 2023 后的参数校验）──
_MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 鱼塘的登录态：借它的凭证，省一次扫码
_CRED_CANDIDATES = [
    os.path.expanduser(r"~\.dsh\bili-duty\bili_credential.json"),
]


def _is_risk(text):
    """这段错误文本是不是「风控」？风控才走降级搜索，别的原因（比如 mid 错）不该降。

    2026-11-26 实测的形态：
      · `API code=-352 msg=风控校验失败`（空间接口最常见的）
      · `HTTP 412`（B站 用它表示风控拦截，不是 HTTP 语义里的先决条件失败）
      · `风控 -412（请求太频繁）`（`_api` 里自己包装的）
    """
    t = str(text or "")
    return ("-352" in t) or ("412" in t) or ("风控" in t)


def _load_cookie():
    """从鱼塘的凭证文件读 cookie。**读不到就空着**——公开接口不需要登录。"""
    for p in _CRED_CANDIDATES:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            # bilibili_api 的 Credential 结构
            parts = []
            for k in ("sessdata", "bili_jct", "buvid3", "dedeuserid", "ac_time_value"):
                v = d.get(k)
                if v:
                    parts.append("%s=%s" % (
                        {"sessdata": "SESSDATA", "bili_jct": "bili_jct",
                         "buvid3": "buvid3", "dedeuserid": "DedeUserID",
                         "ac_time_value": "ac_time_value"}[k], v))
            if parts:
                return "; ".join(parts)
        except Exception:
            continue
    return ""


def _mixin_key(img_key, sub_key):
    raw = img_key + sub_key
    return "".join(raw[i] for i in _MIXIN_TAB)[:32]


def _wbi_sign(params, img_key, sub_key):
    """给参数加 wts + w_rid。**返回新 dict，不改原对象。**"""
    p = dict(params)
    p["wts"] = int(time.time())
    mk = _mixin_key(img_key, sub_key)
    items = sorted(p.items())
    # ⚠️ 值里的 `!'()*` 要剔除，否则签名对不上
    query = urllib.parse.urlencode(
        [(k, re.sub(r"[!'()*]", "", str(v))) for k, v in items])
    p["w_rid"] = hashlib.md5((query + mk).encode("utf-8")).hexdigest()
    return p


@register
class BiliSource(Source):
    type_name = "bili"

    def __init__(self, cfg, http=None, global_cfg=None):
        # ⚠️ 子类重写了构造函数时，**必须把 global_cfg 传下去**——
        # 2026-11-21 漏过这一行：基类加了参数，这里没加，
        # 结果 B站源每次都 TypeError，被 fetch 的 try 吞成「某个源失败」，
        # 验收只看「至少一个源成功」，一直没发现。
        super().__init__(cfg, http=http, global_cfg=global_cfg)
        # ⚠️ **B站 请求强制直连**（2026-11-24 修）。
        # 代理是给 GitHub / arXiv 那些国外源用的；B站 是国内站，走代理反而更容易挂。
        # 实测症状：`fetch.proxy=10808` 但 Clash 没开时，B站 源报
        # `URLError(10061 拒绝连接)`，被 fetch 的 try 吞成一句「某个源失败」。
        # 注意不能只传 `proxy=""` —— `Http` 内部会退回环境变量，这里要用 `direct=True`。
        try:
            from ..http import Http as _H
            self._http = _H(timeout=float((self.global_cfg or {}).get("fetch", {}).get("timeout") or 25),
                            user_agent=_UA, retries=1, direct=True)
        except Exception:
            pass   # 拿不到就沿用父类给的（至少不会更糟）
        self.mode = (self.cfg.get("mode") or "search").lower()
        self.keyword = self.cfg.get("keyword") or ""
        self.mid = self.cfg.get("mid") or 0
        self.order = self.cfg.get("order") or "pubdate"
        self.days = int(self.cfg.get("days") or 7)
        self.with_subtitle = bool(self.cfg.get("with_subtitle", True))
        self.cookie = self.cfg.get("cookie") or _load_cookie()
        # 一轮最多转几条：ASR 是重活（下载+解码+转写），别把整批抓取拖死
        self._asr_left = int(((self.global_cfg or {}).get("asr") or {}).get("max_per_run") or 3)

    # ── 底层请求 ──
    def _headers(self):
        h = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def _api(self, url, params=None):
        """调一个 B站 接口 → dict。**-412 必须抛出来，不能当成空结果。**"""
        http = self._http
        if http is None:
            raise SourceError(self.name, "no http client")
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        try:
            data, _final = http.get_json(url, headers=self._headers())
        except Exception as e:
            raise SourceError(self.name, str(e))
        code = data.get("code")
        if code == -412:
            raise SourceError(self.name, "风控 -412（请求太频繁）")
        if code not in (0, None):
            raise SourceError(self.name, "API code=%s msg=%s" % (code, data.get("message")))
        return data.get("data") or {}

    def _wbi_keys(self):
        """拿 img_key / sub_key（wbi 签名的原料）。失败返回 (None, None)。

        ⚠️ 2026-11-25 修：必须**绕过 `_api` 的 code 检查**。
        cookie 一过期，nav 就返回 `-101 未登录`，而 `_api` 对非 0 code 一律抛异常，
        异常又被这里吞掉 → keys 拿不到 → 不签名 → 抓取报 412/403。
        实际上 nav 在**未登录时照样返回 `wbi_img`**，只要把它取出来就能签名。
        """
        http = self._http
        if http is None:
            return None, None
        try:
            data, _final = http.get_json(
                "https://api.bilibili.com/x/web-interface/nav", headers=self._headers())
            d = (data or {}).get("data") or {}
            wbi = d.get("wbi_img") or {}
            img = (wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
            sub = (wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
            if img and sub:
                return img, sub
        except Exception:
            pass
        return None, None

    # ── 业务 ──
    def fetch(self):
        if self.mode == "up":
            return self._fetch_up()
        return self._fetch_search()

    def _fetch_search(self):
        if not self.keyword:
            raise SourceError(self.name, "mode=search 但没有配 keyword")
        # 搜索接口不需要 wbi，但需要 UA/Referer
        d = self._api("https://api.bilibili.com/x/web-interface/search/type",
                      {"search_type": "video", "keyword": self.keyword,
                       "order": self.order, "page": 1})
        rows = d.get("result") or []
        items = []
        cutoff = time.time() - self.days * 86400
        for r in rows:
            ts = r.get("pubdate") or 0
            if self.days and ts and ts < cutoff:
                continue
            # 标题里有 <em class="keyword"> 高亮标签，要去掉
            title = re.sub(r"<[^>]+>", "", r.get("title") or "")
            it = self._make_item(
                bvid=r.get("bvid") or "",
                title=title,
                desc=r.get("description") or "",
                author=r.get("author") or "",
                ts=ts,
                extra={"play": r.get("play"), "dur": r.get("duration")})
            if it is not None:          # 数据不全的条目直接跳过（见 _make_item 的说明）
                items.append(it)
        return items

    def _fetch_up(self):
        if not self.mid:
            raise SourceError(self.name, "mode=up 但没有配 mid")
        try:
            return self._fetch_up_pages()
        except SourceError as e:
            # **风控时降级到搜索**（2026-11-26）：
            # `/x/space/wbi/arc/search` 对这个接口风控很严（实测连续 25 次
            # `-352 风控校验失败` / `HTTP 412`，cookie 有效也没用），
            # 但**搜索接口是好的**（同一个 cookie、同一台机器）。
            # 所以空间接口被风控时，改用「按 UP 名搜 + 按 author 精确过滤」。
            # 代价：搜索每页只给 20 条、拿不到完整历史（对「每天发一条」的 UP
            # 够覆盖半个月）。这个取舍写在 `downgrade_note` 里，不静默。
            if not _is_risk(str(e)):
                raise
            # 降级搜索**自己也可能被风控**（实测：空间接口被拦时，短时间内再打
            # 搜索接口同样吃 412）。这时候要把两边原因都报出来 ——
            # 只说「HTTP 412」用户分不清是哪一步挂的，也不知道已经试过降级。
            try:
                items = self._fetch_up_via_search()
            except SourceError as e2:
                raise SourceError(
                    self.name,
                    "空间接口被风控（%s）；降级按 UP 名搜索也失败（%s）"
                    % (str(e)[:50], str(e2)[:50]))
            self.downgrade_note = ("空间接口被风控（%s），已降级到按 UP 名搜索"
                                   "（只拿得到最近约 20 条）" % str(e)[:60])
            return items

    def _fetch_up_pages(self):
        """空间接口（wbi 签名）翻页取全部投稿。"""
        # ⚠️ 2026-11-25 修：`/x/space/arc/search` 已被 B站 废弃
        # （匿名报 -799 限流、带 cookie 报 HTTP 412）。必须走 wbi 签名版
        # `/x/space/wbi/arc/search`；同时翻页取完整个投稿列表
        # （「手动扒取」不设条数上限；days=0 时时间也不限）。
        img, sub = self._wbi_keys()
        items = []
        cutoff = time.time() - self.days * 86400
        pn = 1
        while pn <= 50:
            params = {"mid": self.mid, "ps": 20, "pn": pn, "order": "pubdate"}
            if img and sub:
                params = _wbi_sign(params, img, sub)
            d = self._api("https://api.bilibili.com/x/space/wbi/arc/search", params)
            vlist = (d.get("list") or {}).get("vlist") or []
            if not vlist:
                break
            for v in vlist:
                ts = v.get("created") or 0
                if self.days and ts and ts < cutoff:
                    continue
                it = self._make_item(
                    bvid=v.get("bvid") or "",
                    title=v.get("title") or "",
                    desc=v.get("description") or "",
                    author=v.get("author") or "",
                    ts=ts,
                    extra={"play": v.get("play"), "length": v.get("length")})
                if it is not None:      # 数据不全的跳过（见 _make_item 的说明）
                    items.append(it)
            page = d.get("page") or {}
            total = page.get("count") or 0
            if total and pn * 20 >= total:
                break
            pn += 1
        return items

    def _fetch_up_via_search(self):
        """降级路径：用搜索接口按 UP 名搜，再按 author 精确过滤。

        UP 名的来源优先级：`cfg.author` → `cfg.keyword` → 从 `name` 里剥掉「B站·」。
        **只保留 author 完全等于它的** —— 搜索会混进别人的视频（尤其名字相近的号）。
        """
        kw = (self.cfg.get("author") or self.cfg.get("keyword")
              or (self.name or "").replace("B站·", "")).strip()
        if not kw:
            raise SourceError(self.name, "空间接口被风控，而且没有 UP 名可用于搜索")
        items = []
        cutoff = time.time() - self.days * 86400
        seen = set()
        for pn in (1, 2):              # 最多 2 页（40 条），搜索也没有翻页价值
            # ⚠️ **`order` 不能省**（2026-11-26 实测）：少了它搜索返回空 result，
            # 看起来像「搜不到这个 UP」——而实际上参数不完整。
            # 照抄 `_fetch_search` 的参数集，别再自己拼一套。
            d = self._api("https://api.bilibili.com/x/web-interface/search/type",
                          {"search_type": "video", "keyword": kw,
                           "order": self.order or "totalrank", "page": pn})
            rows = d.get("result") or []
            if not rows:
                break
            for r in rows:
                au = (r.get("author") or "").strip()
                if au != kw:
                    continue
                bv = r.get("bvid") or ""
                if not bv or bv in seen:
                    continue
                seen.add(bv)
                ts = r.get("pubdate") or 0
                if self.days and ts and ts < cutoff:
                    continue
                title = re.sub(r"<[^>]+>", "", r.get("title") or "")   # 去高亮标签
                it = self._make_item(bvid=bv, title=title,
                                     desc=r.get("description") or "",
                                     author=au, ts=ts,
                                     extra={"play": r.get("play"),
                                            "duration": r.get("duration")})
                if it is not None:
                    items.append(it)
        if not items:
            raise SourceError(self.name,
                              "空间接口被风控，降级搜索也没有找到这个 UP 的视频"
                              "（UP 名 %r，可能改名了——可在源里配 author 字段指定）" % kw)
        return items

    
    def _make_item(self, bvid, title, desc, author, ts, extra):
        """构造一条 Item。**数据不全就返回 None，让调用方跳过。**

        ⚠️ 为什么必须在这里挡（2026-11-25 体检）：
        B站 API 偶尔会返回缺 `bvid` 或 `title` 的条目。原来无条件构造，后果是：

          ① `bvid` 空 → `url` 空 → `Item.key` 退化成 `sha1(source + "|" + title)`
          ② **如果 `title` 也空 → 同一源下所有这类条目算出同一个 key**
          ③ 于是「好几条残缺数据」被去重成一条，而且账本里是空标题
          ④ 判档还要为它花一次调用（空标题没意义）

        判据：**没有 url 也没有标题的条目，不构成一条内容** —— 跳过比留着好。
        """
        bvid = (bvid or "").strip()
        title = (title or "").strip()
        if not bvid and not title:
            return None                    # 两个都没有：不算一条内容
        url = "https://www.bilibili.com/video/" + bvid if bvid else ""
        summary = (desc or "")[:500]
        # 取字幕：**判得准的关键**，但要多两次请求（详情 + 字幕），所以放开关后面
        if self.with_subtitle and bvid:
            sub = self._subtitle_text(bvid)
            if not sub and self._asr_left > 0:
                # 没有 AI 字幕 → ASR 兜底（`asr.enabled` 默认关，开了才走）
                sub = self._asr_text(bvid)
                if sub:
                    self._asr_left -= 1
            if sub:
                summary = sub[:4000]
        return Item(title=title, url=url, summary=summary,
                    source=self.name, published=str(ts) if ts else "",
                    extra=dict(extra or {}, bvid=bvid, author=author))

    def _subtitle_text(self, bvid):
        """取 AI 字幕。**拿不到就返回空串，不抛**——没字幕是常态，不是错误。"""
        try:
            d = self._api("https://api.bilibili.com/x/web-interface/view",
                          {"bvid": bvid})
            cid = d.get("cid")
            if not cid:
                return ""
            img, sub = self._wbi_keys()
            params = {"bvid": bvid, "cid": cid}
            if img and sub:
                params = _wbi_sign(params, img, sub)
            sd = self._api("https://api.bilibili.com/x/player/wbi/v2", params)
            subs = (sd.get("subtitle") or {}).get("subtitles") or []
            if not subs:
                return ""
            # 字幕语言优先级（2026-11-28 改）：
            #   原来是「第一个 lan 含 zh 的」，而 zh-CN（简体）和 zh-Hant（繁体）
            #   都能命中 —— 视频同时有简繁两版时取哪个是碰运气。
            #   现在显式排序：简体 > 繁体 > 其他中文 > 第一个。
            def _lan_score(s):
                lan = (s.get("lan") or "").lower()
                if lan in ("zh-cn", "zh-hans", "zh"):
                    return 0        # 简体
                if lan in ("zh-hant", "zh-tw", "zh-hk"):
                    return 1        # 繁体
                if lan.startswith("zh"):
                    return 2        # 其他中文
                return 9            # 非中文

            target = sorted(subs, key=_lan_score)[0]
            sub_url = target.get("subtitle_url") or ""
            if not sub_url:
                return ""
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            body, _ = self._http.get_json(sub_url, headers=self._headers())
            texts = [it.get("content", "") for it in (body.get("body") or [])]
            return "\n".join(t for t in texts if t)
        except Exception:
            return ""

    def _asr_text(self, bvid):
        """没有 AI 字幕时的转写兜底。**失败返回空串，不抛**——没装/没网都是常态。"""
        try:
            from ..asr import transcribe_bili
            # transcribe_bili 现在返回 (text, err)，这里只要文本
            _t, _e = transcribe_bili(bvid, self.global_cfg or {})
            if _e:
                print('[asr] 兜底转写失败：%s' % _e)
            return _t
        except Exception:
            return ""
