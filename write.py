# -*- coding: utf-8 -*-
"""写操作：评论 / 动态。

**默认关，且每次都必须 confirm**——这是对外发东西，**发出去收不回来**。

三道闸（少一道都不发）：
    ① 配置 `write.enabled = true`
    ② 请求体里 `confirm: true`
    ③ 内容非空、长度在 B站 限制内

**为什么不做「自动评论」**：用户说的「做读也做写」是「能写」，不是「自动写」。
把开关和确认拆开，是为了让「能写」和「会自己发」之间隔一个人。

⚠️ 投稿（上传视频）**没有实现**：要视频文件 + 封面 + 完整发布流程，而且审核不可控，
和「内容巡检」的定位也不是一回事。
"""
import json
import os
import time
import urllib.parse
import urllib.request

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

MAX_COMMENT = 1000


def _w(cfg):
    return cfg.get("write") or {}


def _state_file(cfg):
    """每日发送计数的落点。和 auto-state.json 放同一个目录（db 或 ledger 旁边）。"""
    outp = cfg.get("output") or {}
    p = outp.get("db") or outp.get("ledger") or "tmp/x"
    return os.path.join(os.path.dirname(p) or ".", "write-state.json")


def _read_state(cfg):
    """今天的计数。**跨天自动归零**——按自然日算，不做滑动窗口。"""
    today = time.strftime("%Y-%m-%d")
    try:
        with open(_state_file(cfg), encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("date") != today:
        return {"date": today, "count": 0}
    return st


def _bump_state(cfg):
    st = _read_state(cfg)
    st["count"] = int(st.get("count") or 0) + 1
    st["last"] = int(time.time())
    try:
        with open(_state_file(cfg), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def _cookie(cfg=None):
    """取登录态。**配置优先，其次才是鱼塘凭证文件**（2026-11-22 加）。

    为什么加了配置这条路：鱼塘插件（`dsh-bili-pond`）卸载后，
    `~/.dsh/bili-duty/bili_credential.json` 一起没了 —— 界面于是永远显示
    「没有登录态」，而用户手上明明有浏览器里的 Cookie 可以贴。
    现在允许在「写评论」设置里直接填，填了就不依赖那个文件。

    优先级：
      ① `write.cookie`（界面里填的整串）
      ② `~/.dsh/bili-duty/bili_credential.json`（鱼塘留下的）
    读不到返回空串——写操作没有登录态一定失败。
    """
    try:
        filled = ((cfg or {}).get("write") or {}).get("cookie") or ""
        if str(filled).strip():
            return str(filled).strip()
    except Exception:
        pass
    try:
        from .sources.bili import _load_cookie
        return _load_cookie() or ""
    except Exception:
        return ""


def _csrf(cookie):
    for part in (cookie or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == "bili_jct":
            return v.strip()
    return ""


def _post(url, data, cookie, timeout=20):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": _UA,
        "Referer": "https://www.bilibili.com/",
        "Cookie": cookie,
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _aid(bvid, timeout=20):
    req = urllib.request.Request(
        "https://api.bilibili.com/x/web-interface/view?bvid=" + bvid,
        headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    return ((d.get("data") or {}).get("aid"))


def check_gates(bvid, text, cfg, confirm):
    """过三道闸。返回 (ok, error)。**不发送任何东西。**"""
    if not _w(cfg).get("enabled"):
        return False, "写操作未启用（配置里 write.enabled = true 才能写）"
    w = _w(cfg)
    plat = (w.get("platform") or "bilibili").strip().lower()
    if plat != "bilibili":
        return False, ("目前只支持发到 bilibili——其他平台（知乎/微博/YouTube）"
                       "都没有开放的评论接口，只能用浏览器模拟，内核里没做")
    if confirm is not True:
        return False, "需要 confirm: true ——这是对外发评论，不能默认执行"
    if not bvid or not bvid.startswith("BV"):
        return False, "bvid 不合法"
    if not text or not text.strip():
        return False, "内容为空"
    # 长度上限：配置值，但**不能超过 B站 自己的硬限制**
    limit = min(int(w.get("max_chars") or 200), MAX_COMMENT)
    if len(text) > limit:
        return False, "内容超长：当前上限 %d 字（可在「写评论」设置里调）" % limit
    # 每日额度：0 = 不限
    cap = int(w.get("max_per_day") or 0)
    if cap:
        used = int(_read_state(cfg).get("count") or 0)
        if used >= cap:
            return False, ("今天已经发了 %d 条，到上限了（可在「写评论」设置里调，"
                           "改成 0 就不限）") % used
    if not _cookie(cfg):
        return False, ("没有登录态（「写评论」设置里没填 Cookie，"
                        "也没有鱼塘凭证文件），写操作无法进行")
    return True, ""


def preview(bvid, text, cfg):
    """预览：将要发什么、闸门过不过。**绝不发送。**"""
    cookie = _cookie(cfg)
    return {
        "bvid": bvid,
        "url": ("https://www.bilibili.com/video/" + bvid) if bvid else "",
        "text": text,
        "length": len(text or ""),
        "enabled": bool(_w(cfg).get("enabled")),
        "has_login": bool(cookie),
        "has_csrf": bool(_csrf(cookie)),
        "would_send": bool(_w(cfg).get("enabled") and cookie and _csrf(cookie)
                           and text
                           and len(text) <= min(int(_w(cfg).get("max_chars") or 200),
                                                MAX_COMMENT)),
        # 把额度和限制一起带出去，界面上能直接显示「今天还能发几条」
        "platform": (_w(cfg).get("platform") or "bilibili"),
        "max_chars": min(int(_w(cfg).get("max_chars") or 200), MAX_COMMENT),
        "used_today": int(_read_state(cfg).get("count") or 0),
        "max_per_day": int(_w(cfg).get("max_per_day") or 0),
        "append_url": bool(_w(cfg).get("append_url")),
    }


def add_comment(bvid, text, cfg, confirm=False):
    """真发评论。→ (ok, payload)。**调用前必须已经过 check_gates。**"""
    ok, err = check_gates(bvid, text, cfg, confirm)
    if not ok:
        return False, {"error": err}
    cookie = _cookie(cfg)
    csrf = _csrf(cookie)
    if not csrf:
        return False, {"error": "cookie 里没有 bili_jct，无法过 CSRF 校验"}
    # 自动附原文链接（B站 评论里带链接有时会被折叠，所以默认关、由配置决定）
    if _w(cfg).get("append_url"):
        u = "https://www.bilibili.com/video/" + bvid
        if u not in (text or ""):
            text = ((text or "").rstrip() + "\n" + u).strip()
        if len(text) > MAX_COMMENT:
            return False, {"error": "加上链接后超过 B站 上限 %d 字" % MAX_COMMENT}
    try:
        aid = _aid(bvid)
        if not aid:
            return False, {"error": "取不到 aid（视频不存在或被限制）"}
        d = _post("https://api.bilibili.com/x/v2/reply/add",
                  {"oid": aid, "type": 1, "message": text, "csrf": csrf},
                  cookie)
        code = d.get("code")
        if code != 0:
            return False, {"error": "B站 拒绝：code=%s msg=%s" % (code, d.get("message"))}
        _bump_state(cfg)          # 只有真发成功才计数
        return True, {"rpid": (d.get("data") or {}).get("rpid"), "aid": aid}
    except Exception as e:
        return False, {"error": "%s: %s" % (type(e).__name__, str(e)[:160])}
