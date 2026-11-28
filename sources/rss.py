# -*- coding: utf-8 -*-
"""RSS / Atom 数据源。

**为什么用 xml.etree 而不是 feedparser**：内核要零第三方依赖。
feedparser 更宽容（能修坏 XML），但装它就得维护 venv，而巡检是要放计划任务里长期跑的。

⚠️ **解析失败不要吞**：RSS 源经常返回一坨 HTML 错误页（Cloudflare 拦截），
   那种情况必须报出来，否则表现为「这个源今天没内容」——看起来像正常。
"""
import re
import xml.etree.ElementTree as ET

from .base import Item, Source, SourceError, register

# RSS 2.0 的 item 字段在不同实现里命名不一致，这里统一认几种
_TITLE = ("title",)
_LINK = ("link", "guid")
_DESC = ("description", "summary", "content", "encoded")
_DATE = ("pubDate", "published", "updated", "date")


def _local(tag):
    """剥掉命名空间：`{http://www.w3.org/2005/Atom}title` → `title`。"""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _text(node, names):
    for child in node:
        if _local(child.tag) in names and (child.text or "").strip():
            return child.text.strip()
    return ""


def _link_of(node):
    """取条目的链接 —— **同时支持 RSS 2.0 和 Atom 两种写法**。

    RSS 2.0: `<link>https://example.com/a</link>`      → 读文本
    Atom:    `<link href="https://example.com/a"/>`     → 读 href 属性（文本是空的）

    原来只用 `_text(node, ("link", "guid"))`，Atom 源的 URL 全部取到空串。
    实测后果：arXiv 抓了 132 条，**条条没有链接**；阮一峰周刊 3 条也全丢。
    """
    # ⚠️ 顺序很重要（2026-11-28 修）：
    #   arXiv 的每个 entry 有多个 <link>（alternate / pdf / self / related），
    #   原来「遇到第一个有 href 的就返回」——**拿到哪个取决于 XML 里的顺序**。
    #   顺序一变，同一篇文章就算出两个不同的 key：账本里变成两条，
    #   一条 tier=3 一条 tier=2，界面和笔记各读一条 → 用户看到「笔记标 2、软件标 3」。
    #
    #   实测规模：67 组「同标题既有 u: 又有 t:」，全是这么来的。
    #
    # 改法：**先找 rel="alternate"**（那才是文章页），找不到再退回任意 link。
    cand = []
    for child in node:
        if _local(child.tag) not in _LINK:
            continue
        cand.append(child)

    # ① 优先 rel="alternate" 的 href
    for child in cand:
        h = (child.get("href") or "").strip()
        if h and (child.get("rel") or "").lower() == "alternate":
            return h

    # ② 退而求其次：文本形式的 <link>URL</link>（RSS 2.0）
    for child in cand:
        t = (child.text or "").strip()
        if t.startswith(("http://", "https://")):
            return t

    # ③ 最后才是任意 href（排除 pdf / self，它们不是文章页）
    for child in cand:
        h = (child.get("href") or "").strip()
        rel = (child.get("rel") or "").lower()
        if h and rel not in ("self", "related", "enclosure"):
            return h

    # ④ 实在没有，返回第一个非空 href（总比空串强）
    for child in cand:
        h = (child.get("href") or "").strip()
        if h:
            return h

    return ""


def _strip_html(s):
    """摘要里常带 HTML，抽掉标签只留文字。"""
    if not s:
        return ""
    s = re.sub(r"<script[^>]*>.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


@register
class RssSource(Source):
    type_name = "rss"

    def fetch(self):
        http = self._http
        if http is None:
            raise SourceError(self.name, "no http client")
        try:
            txt, _final = http.get_text(self.url)
        except Exception as e:
            raise SourceError(self.name, str(e))

        head = txt.lstrip()[:200].lower()
        if not head.startswith("<?xml") and "<rss" not in head and "<feed" not in head:
            # 典型情况：被 WAF 挡了，返回的是 HTML 错误页
            raise SourceError(
                self.name, "not rss/atom (got %s...)" % txt.lstrip()[:60].replace("\n", " "))

        try:
            root = ET.fromstring(txt)
        except ET.ParseError as e:
            raise SourceError(self.name, "xml parse: %s" % e)

        nodes = [n for n in root.iter() if _local(n.tag) in ("item", "entry")]
        items = []
        for n in nodes:
            title = _text(n, _TITLE)
            # ⚠️ **链接有两种写法**（2026-11-25 体检发现）：
            #   RSS 2.0: <link>https://...</link>          ← 文本
            #   Atom:    <link href="https://..."/>        ← 属性，且 .text 是空的
            # 原来只用 `_text()` 取文本，于是**所有 Atom 源（arXiv、阮一峰）的 URL 全丢**——
            # 实测 arXiv 抓了 132 条，条条没有链接，用户点不进原文。
            url = _link_of(n)
            desc = _strip_html(_text(n, _DESC))
            date = _text(n, _DATE)
            if not title:
                continue
            items.append(Item(title=title, url=url, summary=desc[:600],
                              source=self.name, published=date))
        return items
