"""download —— 从 pipeline.py 拆出"""

import io
import json
import os
import re
import time
import urllib.request

from . import config as C
from ._util import _dlog, _now, _prog, _slug, _try_write
from .http import Http
from .sources.bili import _load_cookie
from .store import Store

_BV_RE = re.compile(r"/video/(BV[0-9A-Za-z]+)")

_FILE_TYPES = ("video/", "audio/", "image/", "application/pdf", "application/zip",
               "application/x-zip", "application/epub+zip", "application/octet-stream")

_FILE_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v",
              ".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus",
              ".pdf", ".epub", ".zip", ".jpg", ".jpeg", ".png", ".gif", ".webp")

_CT_EXT = {"video/mp4": ".mp4", "video/webm": ".webm", "video/x-flv": ".flv",
           "video/quicktime": ".mov", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
           "audio/flac": ".flac", "audio/x-flac": ".flac", "audio/wav": ".wav",
           "audio/ogg": ".ogg", "application/pdf": ".pdf", "application/zip": ".zip",
           "application/epub+zip": ".epub", "image/jpeg": ".jpg",
           "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}



def download_video(cfg, item, cluster="", tier=None, min_tier=2, log=print):
    """把这条内容的 B站 视频下到本地。返回文件路径；跳过或失败返回空串。

    三道筛子按顺序过，任何一道不过就跳过：
    ① `output.download_video` 打开
    ② 评分够格：`output.video_min_tier`（**0 = 沿用写笔记的 judge.min_tier**）
    ③ 方向命中：`output.video_dirs` 为空 = 不限；否则 cluster 要能对上其中一个

    ① ② 不过就**静默返回**——「不够格」的内容每轮都有一堆，log 出来只会刷屏。
    ③ 不过会 log 一行：那是用户显式挑的名单，得让他知道为什么没下。
    """
    outp = cfg.get("output") or {}
    if not outp.get("download_video"):
        return ""
    # ② 评分门槛
    need = int(outp.get("video_min_tier") or 0) or int(min_tier or 2)
    if tier is None or int(tier) < need:
        return ""
    bv = _bvid(item.url)
    # ③ 方向过滤：B站 和非 B站 都要过这一道
    want = [str(x).strip() for x in (outp.get("video_dirs") or []) if str(x).strip()]
    if want:
        cl = (cluster or "").strip()
        hit = bool(cl) and any((w in cl) or (cl in w) for w in want)
        if not hit:
            log("[video] %s 不在选定方向（%s），跳过；这条的簇是「%s」"
                % (bv, "、".join(want), cl or "空"))
            return ""
    root = (outp.get("video_root") or "").strip()
    if not root:
        nr = (outp.get("notes_root") or "").strip()
        if not nr:
            log("[video] 开了下载，但 notes_root 和 video_root 都没配，跳过")
            return ""
        root = os.path.join(nr, "_videos")
    fc = cfg.get("fetch") or {}
    http = Http(timeout=fc.get("timeout") or 25, user_agent=fc.get("user_agent"),
                retries=1, proxy=fc.get("proxy"))

    # 非 B站 的走直链：URL 指向文件就下，指向网页/JSON 就静默跳过（见 _download_direct）。
    if not bv:
        return _download_direct(cfg, item, cluster, root, http, log=log)

    d = os.path.join(root, _slug(cluster or "_未归类", 30))
    path = os.path.join(d, "%s %s.mp4" % (time.strftime("%Y%m%d"), _slug(item.title, 60)))
    if os.path.exists(path):
        return path        # 已经下过，不重复拉
    # 借鱼塘的登录态：不带 cookie 时 playurl 经常只给 360P 或直接拒。
    try:
        from .sources.bili import _load_cookie
        ck = _load_cookie() or ""
    except Exception:
        ck = ""
    hdrs = {"Referer": "https://www.bilibili.com/"}
    if ck:
        hdrs["Cookie"] = ck
    try:
        os.makedirs(d, exist_ok=True)
        # ⚠️ playurl **必须带 cid**（分 P 的 id）。只给 bvid 会返回 code=-400「请求错误」，
        # 看起来像签名/风控问题，其实只是缺参数——2026-11-22 在这里绕了三轮。
        vj, _ = http.get_json(
            "https://api.bilibili.com/x/web-interface/view?bvid=" + bv, headers=hdrs)
        vd = vj.get("data") or {}
        pages = vd.get("pages") or []
        cid = (pages[0].get("cid") if pages else vd.get("cid")) or 0
        if not cid:
            log("[video] %s 拿不到 cid，跳过" % bv)
            return ""
        # fnval=0 → 单个 mp4（durl 里就是直链）；fnval=1/16 → DASH，音视频分开要自己合，别用。
        j, _ = http.get_json(
            "https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&qn=64&fnval=0&fnver=0"
            % (bv, cid), headers=hdrs)
        durl = ((j.get("data") or {}).get("durl") or [])
        if not durl:
            log("[video] %s 拿不到直链（要登录/大会员，或被风控），跳过" % bv)
            return ""
        cap = int(((cfg.get("limits") or {}).get("max_download_mb")) or 200) * 1024 * 1024
        size = int(durl[0].get("size") or 0)
        if size and size > cap:
            log("[video] %s 有 %d MB，超过 %d MB 上限，跳过"
                % (bv, size // 1024 // 1024, cap // 1024 // 1024))
            return ""
        http.download(durl[0].get("url") or "", path, headers=hdrs, max_bytes=cap)
        log("[video] 已下载 %s" % os.path.basename(path))
        return path
    except Exception as e:
        log("[video] %s 下载失败：%s" % (bv, e))
        return ""



def _download_direct(cfg, item, cluster, root, http, log=print):
    """非 B站 内容：URL 指向文件就下，指向网页就**静默跳过**。

    为什么静默：RSS/网页源里绝大多数条目指向的是文章页，挨个 log 会把日志刷满。
    只有「确实是文件但下不了」（太大/网络错）才说话。
    """
    url = (item.url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    ct, size = _probe_file(url, http)
    if not _looks_like_file(ct, url):
        return ""
    cap = int(((cfg.get("limits") or {}).get("max_download_mb")) or 200) * 1024 * 1024
    if size and size > cap:
        log("[file] %s 有 %d MB，超过 %d MB 上限，跳过"
            % (url[:60], size // 1024 // 1024, cap // 1024 // 1024))
        return ""
    d = os.path.join(root, _slug(cluster or "_未归类", 30))
    path = os.path.join(d, "%s %s%s"
                        % (time.strftime("%Y%m%d"), _slug(item.title, 60), _ext_of(ct, url)))
    if os.path.exists(path):
        return path
    try:
        os.makedirs(d, exist_ok=True)
        http.download(url, path, max_bytes=cap)
        log("[file] 已下载 %s" % os.path.basename(path))
        return path
    except Exception as e:
        log("[file] %s 下载失败：%s" % (url[:60], e))
        return ""



def _probe_file(url, http, hdrs=None, timeout=15):
    """探这个 URL 指向什么：返回 (content_type, 总字节数)，失败返回 ("", 0)。

    用 `Range: bytes=0-0` 而不是 HEAD——有些 CDN 不认 HEAD 但认 Range，
    而且 Range 能顺带从 `Content-Range` 里拿到文件总大小（判断要不要下之前先知道多大）。
    """
    h = {"Accept": "*/*", "Range": "bytes=0-0"}
    h.update(hdrs or {})
    try:
        req = urllib.request.Request(url, headers=h)
        with http._opener.open(req, timeout=timeout) as r:
            ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            cr = r.headers.get("Content-Range") or ""
            size = 0
            if "/" in cr:
                try:
                    size = int(cr.rsplit("/", 1)[-1])
                except Exception:
                    size = 0
            return ct, size
    except Exception:
        return "", 0



def _looks_like_file(ct, url):
    """这个 URL 是不是「文件」。网页 / JSON / XML 一律算不是。"""
    if ct:
        if ct.startswith("text/") or "html" in ct or "json" in ct or "xml" in ct:
            return False
        if ct == "application/octet-stream":
            return True           # 通用二进制，通常是文件但不告诉你是什么
        if ct.startswith(_FILE_TYPES):
            return True
    low = (url or "").lower().split("?")[0]
    return low.endswith(_FILE_EXTS)



def _ext_of(ct, url):
    low = (url or "").lower().split("?")[0]
    for e in _FILE_EXTS:
        if low.endswith(e):
            return e
    return _CT_EXT.get(ct, ".bin")



def _bvid(url):
    """从 B站 URL 里取 BV 号，取不到返回空串。"""
    m = _BV_RE.search(url or "")
    return m.group(1) if m else ""



def _bvid_of(url):
    """从 URL 里取 BV 号；不是 B站 视频返回空串。"""
    m = re.search(r"/(BV[0-9A-Za-z]{10})", url or "")
    return m.group(1) if m else ""



def _safe_name(name):
    """文件名去掉 Windows 不允许的字符。"""
    return re.sub(r'[\\/:*?"<>|]', "-", (name or "").strip())[:120]
