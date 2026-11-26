# -*- coding: utf-8 -*-
"""任意 JSON API 数据源 —— **最灵活的一种，加源基本只用改配置**。

配置示例：

```json
{
  "name": "arXiv cs.AI",
  "type": "api",
  "url": "http://export.arxiv.org/api/query?...",
  "path": "",                        // 列表在 JSON 的哪一层，留空=根就是列表
  "fields": {                        // 字段映射，默认按这几个名字猜
    "title": "title",
    "url": "id",
    "summary": "summary"
  },
  "headers": {"X-Foo": "bar"},       // 可选
  "quota": 3
}
```

`path` 用点号表示层级，例如 `"data.list"`。数组下标也支持：`"items.0.children"`。
"""
from .base import Item, Source, SourceError, register


def _pick(obj, path):
    """按 `a.b.0.c` 取值。取不到返回 None。"""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return None
        else:
            return None
        if cur is None:
            return None
    return cur


def _as_text(v):
    """把任意 JSON 值压成一行文字。

    arXiv 的 title 里带换行、有些 API 给的是 `{text: ...}` 这种结构——
    **统一在这里拍平**，下游就不用各写一套。
    """
    if v is None:
        return ""
    if isinstance(v, str):
        return " ".join(v.split())
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return " ".join(_as_text(x) for x in v if x)
    if isinstance(v, dict):
        for k in ("text", "value", "name", "title", "content"):
            if k in v:
                return _as_text(v[k])
        return ""
    return str(v)


@register
class ApiSource(Source):
    type_name = "api"

    def fetch(self):
        http = self._http
        if http is None:
            raise SourceError(self.name, "no http client")

        headers = self.cfg.get("headers") or {}
        try:
            data, _final = http.get_json(self.url, headers=headers)
        except Exception as e:
            raise SourceError(self.name, str(e))

        rows = _pick(data, self.cfg.get("path") or "")
        if not isinstance(rows, list):
            # 有些 API 把列表包在任意一层，兜一下：找第一个非空 list
            rows = self._find_list(data)
        if not isinstance(rows, list):
            raise SourceError(self.name, "no list found (path=%r)" % self.cfg.get("path"))

        fm = self.cfg.get("fields") or {}
        f_title = fm.get("title") or "title"
        f_url = fm.get("url") or "url"
        f_sum = fm.get("summary") or "summary"
        # URL 兜底模板：`fields.url_fallback`，形如
        #   "https://news.ycombinator.com/item?id={objectID}"
        # 只在主 url 字段取不到时用（见下面构造 Item 那段）。
        f_url_fallback = (fm.get("url_fallback") or "").strip()
        # 热度：配置里 `fields.hot` 显式指定优先；没配就**自动认常见字段名**
        # （2026-11-22 加）。为什么要自动认：V2EX 的 `replies`、HN 的 `points` /
        # `num_comments`、GitHub 的 `stars` 都在响应里，只是以前没提取——
        # 而排行页要的就是这个数。显式配置永远赢，自动认只是兜底。
        f_hot = fm.get("hot") or ""

        # 常见热度字段名，按可信度排（越靠前越像「热度」而非「大小」）
        _HOT_KEYS = ("play", "view", "views", "replies", "num_comments", "comments",
                     "points", "score", "stars", "stargazers", "likes", "hot")

        def _hot_of(row):
            """取这一行的热度值；取不到返回 None（**不是 0**，0 和"没有"要分开）。"""
            if f_hot:
                v = _pick(row, f_hot)
                try:
                    return int(v)
                except Exception:
                    return None
            for k in _HOT_KEYS:
                if k in row:
                    try:
                        return int(row[k])
                    except Exception:
                        continue
            return None

        items = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            title = _as_text(_pick(r, f_title))
            if not title:
                continue
            hot = _hot_of(r)
            # URL：配置的字段取不到时，用 `fields.url_fallback` 模板兜底。
            # 为什么需要它（2026-11-25）：Hacker News 的 **Ask HN / Launch HN 是站内帖**，
            # Algolia API 对它们只给 `objectID`、`url` 是 null —— 于是这些条目
            # 在界面上**点不开**。而 `https://news.ycombinator.com/item?id={objectID}`
            # 一直有效。
            # 模板里用 `{字段名}` 占位，取这一行里的值；取不到就留空（不报错）。
            _u = _as_text(_pick(r, f_url))
            if not _u and f_url_fallback:
                try:
                    _u = f_url_fallback.format(**{k: (_as_text(v) or "")
                                                  for k, v in r.items()
                                                  if isinstance(k, str)})
                except Exception:
                    _u = ""
            items.append(Item(
                title=title,
                url=_u,
                summary=_as_text(_pick(r, f_sum))[:600],
                source=self.name,
                extra=({"hot": hot} if hot is not None else {}),
            ))
        return items

    @staticmethod
    def _find_list(data):
        """在 JSON 里找「最大的那个字符串列表」——宽松兜底。"""
        best = None
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, list):
                if cur and isinstance(cur[0], dict):
                    if best is None or len(cur) > len(best):
                        best = cur
                stack.extend(cur[:5])
            elif isinstance(cur, dict):
                stack.extend(list(cur.values())[:10])
        return best
