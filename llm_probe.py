"""机器能力探测：哪些模型能用 / ASR 能不能跑"""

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
import shutil

from ._base import _ASR_PROBE
from .auto_loop import _auto_read_state, _in_window
from .judge import Judge


def _probe_module(py, mod, pylibs=""):
    """用指定解释器试 import 一个模块。失败一律 False，不抛。

    `pylibs`：包装在非系统目录时（用户要求「软件不装 C 盘」）必须把它加进
    **PYTHONPATH** 才 import 得到——否则会误报「没装」，而实际上装了。
    """
    env = dict(os.environ)
    pl = str(pylibs or "").strip()
    if pl:
        env["PYTHONPATH"] = pl + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        r = subprocess.run([py, "-c", "import " + mod],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=20, env=env)
        return r.returncode == 0
    except Exception:
        return False



def _probe_asr_cached(py, pylibs=""):
    now = time.time()
    c = _ASR_PROBE
    # 缓存键带上 pylibs——换了目录不能还拿上次的结论
    if c["py"] == py and c["pylibs"] == pylibs and (now - c["at"]) < 25:
        return c["val"]
    val = _probe_module(py, "faster_whisper", pylibs)
    _ASR_PROBE.update({"at": now, "py": py, "pylibs": pylibs, "val": val})
    return val



def _llm_caps(cfg):
    """评级 / 对话到底能不能用。

    **之前完全没检测**——没 key 时评级只显示「判了 0」、对话发了才失败，
    用户只会觉得「坏了」。key 可能来自配置、环境变量或 Windows 注册表，
    所以直接问 `Judge`，不要自己拼一套判断。

    ⚠️ `ok=True` 意味着**点下去会花钱**（按 token 计费），这一点必须写进 reason。
    """
    out = {}
    try:
        from .judge import Judge
    except Exception:
        return out
    for name in ("judge", "chat"):
        blk = cfg.get(name) or {}
        if not blk.get("enabled", True):
            out[name] = {"enabled": False, "ok": False, "reason": "未启用"}
            continue
        try:
            j = Judge(C.llm_for(cfg, name))
            api, model, has = (j.api or ""), (j.model or ""), bool(j.key)
        except Exception:
            api = model = ""
            has = False
        out[name] = {
            "enabled": True, "ok": has, "api": api, "model": model,
            "reason": (("可用：%s / %s（调用按 token 计费）" % (api, model)) if has
                       else "没有 API key：配置、环境变量、注册表都没找到"),
        }
    return out



def _capabilities(cfg):
    """各项能力到底能不能用、**为什么不能用**。

    为什么要这个：ASR / 写操作都是「静默降级」——用不了不报错，只是没效果。
    界面上必须能看见原因，否则用户只会觉得「坏了」。
    """
    out = {}
    a = cfg.get("asr") or {}
    if not a.get("enabled"):
        out["asr"] = {"enabled": False, "ok": False, "reason": "未启用"}
    elif getattr(sys, "frozen", False) and not (a.get("python") or "").strip():
        # exe 里没有 Python 运行时，sys.executable 是 Patrol.exe 本身
        out["asr"] = {"enabled": True, "ok": False,
                      "reason": "exe 里没有 Python 运行时，要配 asr.python 指向装好依赖的解释器"}
    else:
        py = (a.get("python") or "").strip() or sys.executable
        if (a.get("engine") or "local").strip().lower() == "api":
            # 云端模式不看本机装没装包，只看转写服务的 key 配没配
            key = str(((a.get("api") or {}).get("key")) or "").strip()
            out["asr"] = ({"enabled": True, "ok": True, "reason": "云端 API（" +
                           str(((a.get("api") or {}).get("model")) or "?") + "）"}
                          if key else
                          {"enabled": True, "ok": False,
                           "reason": "云端模式还没配转写服务的 key"})
        elif not _probe_asr_cached(py, a.get("pylibs")):
            pl = str(a.get("pylibs") or "").strip()
            out["asr"] = {"enabled": True, "ok": False,
                          "reason": "这个解释器找不到 faster-whisper：" + py +
                                    ("（已尝试 PYTHONPATH=" + pl + "）" if pl else
                                     "（可以把它装到别的目录，并在「依赖目录」里填上）")}
        else:
            ff = (a.get("ffmpeg") or "").strip() or (shutil.which("ffmpeg") or "")
            out["asr"] = ({"enabled": True, "ok": True, "reason": "可用"}
                          if ff else {"enabled": True, "ok": False, "reason": "找不到 ffmpeg"})

    # 本机已装了哪些 whisper 大小——界面要拿它标注「已装 / 未装（选了会去下载）」。
    # 不标的话，`base`（没装）和 `medium`（装了）长得一样，选了才发现要联网下载。
    try:
        _cache = ((cfg.get("asr") or {}).get("cache_dir") or "").strip() or r"D:\models\whisper"
        _inst = []
        if os.path.isdir(_cache):
            for _d in os.listdir(_cache):
                if _d.startswith("models--Systran--faster-whisper-"):
                    _inst.append(_d[len("models--Systran--faster-whisper-"):])
        if isinstance(out.get("asr"), dict):
            out["asr"]["installed"] = sorted(_inst)
    except Exception:
        pass

    w = cfg.get("write") or {}
    if not w.get("enabled"):
        out["write"] = {"enabled": False, "ok": False, "reason": "未启用（默认关）"}
    else:
        try:
            # ⚠️ 用 write 模块自己的 `_cookie(cfg)`，不是 `_load_cookie()`：
            # 后者只读鱼塘的凭证文件，而 2026-11-22 起「写评论」设置里可以
            # 直接填 Cookie（那个文件随鱼塘插件卸载没了）。两处判断必须同源，
            # 否则会出现「设置里填了、能力标签还说没有登录态」。
            from .write import _cookie as _write_cookie
            ck = _write_cookie(cfg) or ""
        except Exception:
            ck = ""
        # ⚠️ 光判断「cookie 非空」不够（2026-11-22 自查发现）：
        # 缺 SESSDATA 就发不了评论，缺 bili_jct 就过不了 CSRF 校验——
        # 但只要有任意一条 cookie，`bool(ck)` 就是 True，界面照样显示「可用」。
        # 现在逐个字段点名，缺哪个直接写进 reason。
        parts = {}
        for part in ck.split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip():
                parts[k.strip()] = v.strip()
        missing = [n for n in ("SESSDATA", "bili_jct") if not parts.get(n)]
        if not ck:
            out["write"] = {"enabled": True, "ok": False,
                            "reason": "没有登录态（设置里没填 Cookie，也没有鱼塘凭证文件）"}
        elif missing:
            out["write"] = {"enabled": True, "ok": False,
                            "reason": "登录态缺 %s——发不出去（缺 SESSDATA 是没登录，"
                                      "缺 bili_jct 是过不了 CSRF）" % "、".join(missing)}
        else:
            out["write"] = {"enabled": True, "ok": True, "reason": "可用"}

    # 自动跑：能跑不算本事，要说清「多久一次 / 今天剩几次 / 上次什么时候」。
    # 这几项单独给字段而不是只塞进 reason——界面上要排版，不是打印一句话。
    au = cfg.get("auto") or {}
    _cap = int(au.get("max_per_day") or 24)
    _gap = max(5, int(au.get("interval_minutes") or 30))
    if au.get("enabled"):
        st = _auto_read_state(cfg)
        used = int(st.get("count") or 0)
        _inw = _in_window(au)
        out["auto"] = {
            "enabled": True, "ok": used < _cap,
            "interval_minutes": _gap, "used": used, "cap": _cap,
            "last_ts": int(st.get("last") or 0),
            # 时间窗（2026-11-23）：界面要能显示「现在不在时段内」，
            # 否则用户看到「已启用但没动静」会以为坏了。
            "in_window": _inw, "window": str(au.get("window") or ""),
            "reason": ("每 %d 分钟一次，今天已跑 %d/%d 次" % (_gap, used, _cap))
                      + ("" if used < _cap else "（今天额度用完，明天再跑）")
                      + ("" if _inw else "（现在不在时段 %s 内）" % str(au.get("window") or "")),
        }
    else:
        out["auto"] = {"enabled": False, "ok": False, "interval_minutes": _gap,
                       "in_window": _in_window(au), "window": str(au.get("window") or ""),
                       "used": 0, "cap": _cap, "last_ts": 0,
                       "reason": "未启用（默认关）"}

    out.update(_llm_caps(cfg))
    return out



def _available_models(cfg):
    """**只列真的能用的**：有 key 的云端 + 本机 Ollama 已有的模型。

    为什么不全列：列一堆选不了的，用户点下去只会报错——
    「能选」和「能用」不该是两个词表。
    """
    out = []
    cloud = (
        ("deepseek", "DeepSeek", [
            ("deepseek-chat", "DeepSeek-V4.1-Flash", "快、便宜"),
            ("deepseek-reasoner", "DeepSeek-V4-Pro", "强推理、慢")]),
        ("zhipu", "智谱 GLM", [
            ("glm-4-flash", "GLM-4-Flash", "免费、快"),
            ("glm-4-plus", "GLM-4-Plus", "旗舰")]),
        ("openai", "OpenAI", [
            ("gpt-4o-mini", "GPT-4o-mini", "便宜、快"),
            ("gpt-4o", "GPT-4o", "更强")]),
        ("qwen", "通义", [
            ("qwen-turbo", "Qwen-Turbo", "快"),
            ("qwen-plus", "Qwen-Plus", "均衡")]),
    )
    from .judge import Judge
    for api, label, models in cloud:
        try:
            if not Judge({"api": api}).key:
                continue
        except Exception:
            continue
        out.append({"label": label, "api": api,
                    "models": [{"id": m, "name": n, "desc": d} for m, n, d in models]})
    # 本机 Ollama（不需要 key，看它在不在、有哪些模型）
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        ms = []
        for m in (d.get("models") or []):
            name = m.get("name") or ""
            if not name:
                continue
            gb = (m.get("size") or 0) / (1024.0 ** 3)
            # 本地模型的「名称」就是它自己（qwen2.5:7b），右侧给大小
            ms.append({"id": name, "name": name, "desc": ("%.1f GB" % gb) if gb else ""})
        if ms:
            out.append({"label": "本地 Ollama", "api": "ollama", "models": ms})
    except Exception:
        pass
    return out



def _usage_recent(limit=20):
    """最近几轮判档的**真实** token 用量（`tmp/judge-usage.jsonl`，一行一轮）。

    没有记录就返回 None —— 前端据此退回「按配置估算」，并且要在界面上说清
    这一行是实测还是估算，别让用户以为从来没跑过也花了这么多钱。
    """
    p = os.path.join(C.PKG_PARENT, "tmp", "judge-usage.jsonl")
    try:
        with open(p, encoding="utf-8") as f:
            lines = f.readlines()[-int(limit):]
    except Exception:
        return None
    recs = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception:
            continue
        if isinstance(r, dict) and (r.get("calls") or r.get("prompt")):
            recs.append(r)
    if not recs:
        return None
    n = len(recs)
    return {
        "rounds": n,
        "avg_items": round(sum(int(r.get("items") or 0) for r in recs) / n, 1),
        "avg_prompt": int(sum(int(r.get("prompt") or 0) for r in recs) / n),
        "avg_completion": int(sum(int(r.get("completion") or 0) for r in recs) / n),
        "last_ts": max(int(r.get("ts") or 0) for r in recs),
        "last_model": recs[-1].get("model") or "",
    }
