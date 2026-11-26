"""B站 对外调用（搜索 / 用户 / 热门 / 排行）"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from . import config as C
from .store import Store
from ._base import _db_path
from .http import Http
from .sources.bili import BiliSource, _wbi_sign


# ── B站工具（只读）：借用 BiliSource 的 cookie / UA / wbi 签名 ──

def _bili_src(cfg):
    """造一个只用来调 API 的 BiliSource——**它不会自己建 http**，得传进去。

    基类 `Source.__init__` 只是 `self._http = http`，默认 None；
    正常抓取路径由 pipeline 建好 http 再传。这里忘了传就会报
    「no http client」——看起来像 B站 挂了，其实是没给它客户端。
    """
    from .http import Http
    from .sources.bili import BiliSource
    fc = cfg.get("fetch") or {}
    http = Http(timeout=fc.get("timeout") or 25,
                user_agent=fc.get("user_agent"),
                retries=int(fc.get("retries") or 2),
                proxy=fc.get("proxy"))
    return BiliSource({"name": "bili-tool", "enabled": True}, http=http, global_cfg=cfg)



def _bili_user(cfg, mid):
    """UP 主：基本信息 + 最近作品。空间接口风控严，失败时把原因带回去。"""
    from .sources.bili import _wbi_sign
    try:
        mid = int(mid)
    except Exception:
        return {"error": "mid 不是数字"}
    try:
        src = _bili_src(cfg)
        img, sub = src._wbi_keys()
        p1 = {"mid": mid}
        if img and sub:
            p1 = _wbi_sign(p1, img, sub)
        info = src._api("https://api.bilibili.com/x/space/wbi/acc/info", p1) or {}
        p2 = {"mid": mid, "pn": 1, "ps": 10, "order": "pubdate"}
        if img and sub:
            p2 = _wbi_sign(p2, img, sub)
        arcs = src._api("https://api.bilibili.com/x/space/wbi/arc/search", p2) or {}
        vlist = ((arcs.get("list") or {}).get("vlist") or [])
        return {
            "user": {
                "mid": mid,
                "name": info.get("name") or "",
                "sign": info.get("sign") or "",
                "level": info.get("level") or 0,
            },
            "videos": [_brief(v) for v in vlist if v.get("bvid")],
        }
    except Exception as e:
        return {"error": str(e)}



def _bili_tool(cfg, kind, **kw):
    """kind: hot / rank / search。**失败返回 {"error"}，不抛**——界面要能显示原因。"""
    try:
        src = _bili_src(cfg)
        if kind == "hot":
            d = src._api("https://api.bilibili.com/x/web-interface/popular",
                         {"pn": int(kw.get("pn") or 1), "ps": 20})
        elif kind == "rank":
            d = src._api("https://api.bilibili.com/x/web-interface/ranking/v2",
                         {"rid": int(kw.get("rid") or 0), "type": "all"})
        elif kind == "search":
            from .sources.bili import _wbi_sign
            params = {"search_type": "video", "keyword": str(kw.get("q") or ""),
                      "page": int(kw.get("page") or 1), "page_size": 20}
            img, sub = src._wbi_keys()
            if img and sub:
                params = _wbi_sign(params, img, sub)
            d = src._api("https://api.bilibili.com/x/web-interface/wbi/search/type", params)
        else:
            return {"error": "未知类型：" + str(kind)}
        if kind == "search":
            # **不把来源限死在 B站**（2026-11-22 用户要求）：
            # B站 有搜索接口，RSS/HTML 源没有——但那些源抓过的东西就在账本里。
            # 所以一次搜索 = B站 即时搜 + 本地账本搜，结果合并、各自带 source。
            q = str(kw.get("q") or "")
            bili_items = [_brief(x) for x in
                          ((d or {}).get("list") or (d or {}).get("result") or [])
                          if x.get("bvid")]
            for it in bili_items:
                it["source"] = "B站"
                it["kind"] = "video"
            local_items = []
            try:
                from .store import Store
                from .mcp import _db_path
                st = Store(_db_path(cfg))
                try:
                    got = st.search(q, limit=20)
                finally:
                    st.close()
                for it in (got.get("items") or []):
                    local_items.append({
                        "bvid": "", "mid": 0,
                        "title": it.get("title") or "",
                        "author": it.get("source") or "",
                        "play": 0,
                        "url": it.get("url") or "",
                        "source": it.get("source") or "",
                        "kind": "local",
                        "tier": it.get("tier") or 0,
                        "why": it.get("why") or "",
                    })
            except Exception:
                pass
            # 本地在前（那是已经判过档的，更可信），B站 在后
            return {"items": local_items + bili_items,
                    "local_count": len(local_items),
                    "bili_count": len(bili_items)}
        items = (d or {}).get("list") or (d or {}).get("result") or []
        bili_items = [_brief(x) for x in items if x.get("bvid")]
        for it in bili_items:
            it["source"] = "B站"
            it["kind"] = "video"

        # **账本里「有热度」的也排进来**（2026-11-22 用户要求「所有来源的热度排序」）。
        # 只取 `hot IS NOT NULL` 的：没有热度的源（纯 RSS）不硬塞一个 0 进去冒充热度，
        # 那会让「没数据」和「热度是 0」混成一个东西。
        local_items = []
        try:
            from .store import Store
            from .mcp import _db_path
            st = Store(_db_path(cfg))
            try:
                rows = st._db.execute(
                    "SELECT title,url,source,tier,hot,why FROM ledger"
                    " WHERE hot IS NOT NULL AND hot > 0"
                    " ORDER BY hot DESC, ts DESC LIMIT 30").fetchall()
            finally:
                st.close()
            for r in rows:
                local_items.append({
                    "bvid": "", "mid": 0,
                    "title": r[0] or "", "author": r[2] or "",
                    "play": int(r[4] or 0),
                    "url": r[1] or "",
                    "source": r[2] or "",
                    "kind": "local",
                    "tier": int(r[3] or 0),
                    "why": r[5] or "",
                    "hot": int(r[4] or 0),
                })
        except Exception:
            pass

        # 合并后按热度统一排序（两边的 hot 是不同口径，但都比「没有数」可比）
        merged = local_items + bili_items
        merged.sort(key=lambda x: -int(x.get("play") or x.get("hot") or 0))
        return {"items": merged,
                "local_count": len(local_items),
                "bili_count": len(bili_items)}
    except Exception as e:
        return {"error": str(e)}



def _brief(it):
    """B站 视频对象 → 界面要的几项（搜索结果的标题带 <em> 高亮标签，去掉）。"""
    owner = it.get("owner") or {}
    stat = it.get("stat") or {}
    return {
        "bvid": it.get("bvid") or "",
        "title": re.sub(r"<[^>]+>", "", str(it.get("title") or "")),
        "author": owner.get("name") or it.get("author") or "",
        "mid": owner.get("mid") or it.get("mid") or 0,
        "play": (stat.get("view") if stat else it.get("play")) or 0,
        "url": "https://www.bilibili.com/video/" + (it.get("bvid") or ""),
    }
