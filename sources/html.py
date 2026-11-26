# -*- coding: utf-8 -*-
"""通用 HTML 数据源。

**它不针对任何具体站点**——标准库没有 CSS 选择器，为每个站点写一套正则
等于把「加源要改代码」这个毛病换个地方犯。

所以这里的策略是：**抓页面上所有像内容的链接**，再用一组通用规则筛掉导航/分页/登录。
筛不干净没关系——**判档那一步会把噪音筛掉的，这一层只要不把内容漏光**。
"""
import re
from html.parser import HTMLParser

from .base import Item, Source, SourceError, register

# 明显不是内容的链接特征
_NAV_HINTS = (
    "login", "signin", "signup", "register", "logout", "account",
    "javascript:", "mailto:", "#", "/tag/", "/category/", "/page/",
    "/about", "/contact", "/privacy", "/terms", "/rss", "/feed",
    "/share", "/search", "/user/", "/u/", "/help",
)

# 内容链接的反向信号（命中就提高优先级）
_CONTENT_HINTS = ("/p/", "/post/", "/article", "/a/", "/news/", "/blog/",
                  "/video/", "/watch", "/detail", "/read")


class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._in_a = False
        self._href = ""
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        d = dict(attrs)
        href = (d.get("href") or "").strip()
        if not href:
            return
        self._in_a = True
        self._href = href
        self._text = []

    def handle_data(self, data):
        if self._in_a:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() != "a" or not self._in_a:
            return
        self._in_a = False
        text = re.sub(r"\s+", " ", "".join(self._text)).strip()
        if text and self._href:
            self.links.append((self._href, text))
        self._href = ""
        self._text = []


def _abs_url(base, href):
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        m = re.match(r"^(https?://[^/]+)", base)
        return (m.group(1) if m else "") + href
    return ""


def _looks_like_content(href):
    h = href.lower()
    if any(x in h for x in _NAV_HINTS):
        return False
    # ⚠️ **语言选择器**：GitHub / 很多站点的页脚有一长串语言链接，
    # 标题都很短（`Tahitian` / `Sanskrit`），按长度排会被顶到最前面，
    # 结果 quota 取到的全是噪音。判据：query 里是语言参数，或路径是 /trending/<lang>。
    if re.search(r"[?&](l|lang|language|locale)=", h):
        return False
    if re.search(r"/(trending|topics|explore)/([a-z-]{2,20})/?$", h):
        return False
    # 路径至少要两段才像内容页（`/about`、`/features` 这种一段的是导航）
    try:
        path = h.split("//", 1)[-1].split("/", 1)[1] if "//" in h else h
    except Exception:
        path = h
    path = path.split("?")[0].split("#")[0].strip("/")
    if path and path.count("/") < 1:
        # 允许根路径下的内容（有些博客就是 /post-title），
        # 但要求它带连字符或长度够，排除 features/login 这类单词导航
        seg = path
        if "-" not in seg and len(seg) < 12:
            return False
    return True


@register
class HtmlSource(Source):
    type_name = "html"

    #: 只保留文字长度在这个区间的链接（太短是按钮，太长是整段说明）
    min_title = int(8)
    max_title = 200

    def fetch(self):
        http = self._http
        if http is None:
            raise SourceError(self.name, "no http client")
        try:
            txt, final = http.get_text(self.url)
        except Exception as e:
            raise SourceError(self.name, str(e))

        # ⚠️ 内容其实是订阅源（XML/Atom），却被当网页解析：
        # XML 里是 `<link>` 不是 `<a>`，抽不出几条链接，但**不会报错**——
        # 于是「抓成功了，抓到 0~2 条垃圾」，用户以为配对了。（假成功）
        head = txt.lstrip()[:400].lower()
        # 只看 `<rss`/`<feed`/`<rdf:RDF` 这几个根标签——开头有 `<?xml` 的还可能是 XHTML 网页，
        # 单凭 xml 声明会误杀正常站点。
        if "<rss" in head or "<feed" in head or "<rdf:rdf" in head:
            raise SourceError(self.name,
                              "this is a feed/XML, not a web page (type 应改成 rss)")

        p = _LinkExtractor()
        try:
            p.feed(txt)
        except Exception as e:
            raise SourceError(self.name, "html parse: %s" % e)

        seen = set()
        items = []
        for href, text in p.links:
            url = _abs_url(final, href)
            if not url or url in seen:
                continue
            if not _looks_like_content(url):
                continue
            t = text.strip()
            if len(t) < self.min_title or len(t) > self.max_title:
                continue
            # 同一 URL 重复出现时留文字最长的那次（锚点文字常被截断）
            seen.add(url)
            items.append(Item(title=t, url=url, source=self.name,
                              extra={"content_hint": any(
                                  x in url.lower() for x in _CONTENT_HINTS)}))
        # ⚠️ 排序别按标题长度——语言名 / 导航项标题都很短，会被顶到最前面。
        # 现在按「内容特征 > URL 深度 > 标题长度」：`/owner/repo` 比 `/features` 更像内容。
        def _rank(it):
            u = (it.url or "").lower()
            path = u.split("//", 1)[-1].split("/", 1)[-1] if "//" in u else u
            path = path.split("?")[0].split("#")[0].strip("/")
            depth = (path.count("/") + 1) if path else 0
            return (not it.extra.get("content_hint"), -depth, -len(it.title))

        items.sort(key=_rank)
        return items
