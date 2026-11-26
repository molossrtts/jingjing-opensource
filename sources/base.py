# -*- coding: utf-8 -*-
"""数据源基类 + 注册表。

**加一个新源要做什么**：在 `sources.json` 里加一条 `{"type": "rss", ...}`。
只有当新源的**格式**（不是地址）是没见过的时候，才需要写一个新 parser 类。

每个 parser 只做一件事：把「这个源的原始响应」变成统一的 `Item` 列表。
判断内容好坏、写不写笔记，都不在这一层。
"""
import hashlib
import time
import urllib.parse as _up

#: 纯追踪参数，只是告诉对方「你从哪点进来的」，**不改变内容是哪一篇**。
#: 去掉它们能显著减少「同一篇文章两个 key」。
_TRACK_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_reader", "utm_social", "utm_brand",
    "fbclid", "gclid", "dclid", "msclkid", "yclid",
    "spm", "scm", "from", "ref", "ref_src", "share_source", "share_medium",
    "vd_source", "si", "feature", "sessionid",
}


def _norm_url(url):
    """归一化 URL，**只用于算去重 key**，不改变展示给用户的链接。

    解决的是实测出来的问题（2026-11-25）：
      爱范儿 RSS 同一篇文章的地址有时是 `...&utm_campaign=`（尾随等号），
      有时是 `...&utm_campaign`（没有）—— sha1 出来是两个 key，
      于是同一篇内容在账本里变成两条、判档两次、写两篇笔记。

    做三件事：
      ① 去掉纯追踪参数（`utm_*` / `fbclid` / `spm` 这些）
      ② 把**值为空**的参数一律去掉（`?a=` 和 `?a` 视为同一个）
      ③ 参数按名排序 —— 顺序不同不该算不同地址

    不做的事：不剥路径、不转小写（有些站点路径区分大小写）。
    """
    u = (url or "").strip()
    if not u:
        return ""
    try:
        p = _up.urlsplit(u)
        if not p.query:
            return u
        kept = []
        for k, v in _up.parse_qsl(p.query, keep_blank_values=True):
            kl = k.lower()
            if kl in _TRACK_PARAMS:
                continue
            if not (v or "").strip():      # 值为空 → 丢掉（`?a=` 等于 `?a`）
                continue
            kept.append((k, v))
        kept.sort()
        q = _up.urlencode(kept)
        return _up.urlunsplit((p.scheme, p.netloc, p.path, q, ""))
    except Exception:
        return u


class Item:
    """一条候选内容。**所有源都产出这个形状**，下游不需要知道它来自哪。"""

    __slots__ = ("title", "url", "summary", "source", "raw_id",
                 "published", "extra")

    def __init__(self, title="", url="", summary="", source="",
                 raw_id="", published=None, extra=None):
        self.title = (title or "").strip()
        self.url = (url or "").strip()
        self.summary = (summary or "").strip()
        self.source = source
        self.raw_id = raw_id
        self.published = published
        self.extra = extra or {}

    @property
    def key(self):
        """稳定去重键。

        **优先用 url**——标题会改（改个错别字、加个前缀），url 不会。
        没有 url 时退到 `源 + 标题`。
        """
        if self.url:
            # ⚠️ **算 key 用归一化后的 url，但 `self.url` 保持原样**（2026-11-25 体检）：
            # 实测爱范儿的 RSS 同一个地址有时是 `...&utm_campaign=`（带尾随等号）、
            # 有时是 `...&utm_campaign`（不带）—— 差一个字符就算出两个不同的 key，
            # 同一篇文章在账本里变成两条、判档两次、写两篇笔记。
            #
            # 归一化只针对 key：**用户看到的链接不变**，免得把有用的参数也砍掉。
            h = hashlib.sha1(_norm_url(self.url).encode("utf-8")).hexdigest()[:16]
            return "u:" + h
        h = hashlib.sha1((self.source + "|" + self.title).encode("utf-8")).hexdigest()[:16]
        return "t:" + h

    def to_dict(self):
        return {
            "key": self.key,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "source": self.source,
            "published": self.published,
            "extra": self.extra,
        }

    def __repr__(self):
        return "<Item %s %s>" % (self.source, self.title[:40])


class SourceError(Exception):
    """抓取失败。**带上源名和原因**，不要吞成 None。"""

    def __init__(self, source, reason):
        super().__init__("%s: %s" % (source, reason))
        self.source = source
        self.reason = reason


class Source:
    """数据源基类。

    子类只需要实现 `fetch()`，返回 `Item` 列表。
    网络请求、重试、超时统一由 `_get()` 处理——**别在子类里各写一套**。
    """

    type_name = "base"

    def __init__(self, cfg, http=None, global_cfg=None):
        self.cfg = cfg or {}
        self.name = self.cfg.get("name") or self.type_name
        self.url = self.cfg.get("url") or ""
        self.quota = int(self.cfg.get("quota") or 1)
        self.enabled = bool(self.cfg.get("enabled", True))
        self._http = http
        # 全局配置：源自己的 cfg 只描述「这一条源」，
        # ASR / judge 这种整机级开关在全局，单独传一份进来。
        self.global_cfg = global_cfg or {}

    def fetch(self):
        raise NotImplementedError

    @classmethod
    def build(cls, cfg, http=None, global_cfg=None):
        return cls(cfg, http=http, global_cfg=global_cfg)


# 注册表：type → 类。**新增类型在这里登记一行**。
_REGISTRY = {}


def register(cls):
    _REGISTRY[cls.type_name] = cls
    return cls


def get_class(type_name):
    return _REGISTRY.get(type_name)


def sniff_type(url, http):
    """抓一段回来判断「这个地址返回的是什么格式」，**不看域名、也不看人怎么选**。

    判据只看头 400 字节：
      `{` / `[`       → api（JSON）
      `<?xml`/`<rss`  → rss（RSS / Atom / RDF）
      其余             → html（当网页解析，抓页面上的链接）

    「类型」这一栏本来就是在问这件事——与其让人猜，不如抓回来认。
    """
    txt, _final = http.get_text(url or "")
    head = (txt or "").lstrip()
    low = head[:400].lower()
    if low.startswith("{") or low.startswith("["):
        return "api"
    if low.startswith("<?xml") or "<rss" in low or "<feed" in low or "<rdf:rdf" in low:
        return "rss"
    return "html"


def make_source(cfg, http=None, global_cfg=None):
    """按配置里的 `type` 造一个源。类型不认识就返回 None（不炸整条流水线）。

    `type` 是空或 `auto` 时按地址现场识别——正常流程里 UI 会在保存时把它落定成
    真实类型，这里的兜底是防「有人手改配置写了 auto」时整条源被静默跳过。
    """
    t = (cfg.get("type") or "").strip().lower()
    if t in ("", "auto"):
        if http is None or not (cfg.get("url") or ""):
            return None
        try:
            t = sniff_type(cfg.get("url") or "", http)
        except Exception:
            return None
        cfg = dict(cfg, type=t)
    cls = get_class(t)
    if cls is None:
        return None
    return cls.build(cfg, http=http, global_cfg=global_cfg)


def known_types():
    return sorted(_REGISTRY.keys())


def now_ts():
    return int(time.time())
