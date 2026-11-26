"""公共小工具：进度回调、slug、日志、落盘。

**这是最底层模块——它不 import 任何兄弟模块。**
为什么要单独一层（2026-11-23）：`fetch.py` 要用 `_prog`，
而 `pipeline.py` 又要 `from .fetch import fetch_all` —— `_prog` 留在 pipeline 会循环 import。

`pipeline.py` 会 `from ._util import *` 里的这些名字，
所以 `pipeline.PROGRESS` / `pipeline._prog` 对外依然可用（`server.py` 不用改）。
"""

import io
import os
import re
import time


#: 当前长任务的进度（2026-11-23）。**module 级、单进程**——服务是单实例的，够了。
#: 为什么不做 SSE：轮询一秒一次，简单、断线自愈、不用管连接生命周期。
PROGRESS = {"stage": "", "done": 0, "total": 0, "detail": "",
            "started": 0.0, "run": ""}



def _prog(stage=None, done=None, total=None, detail=None, run=None):
    """更新进度。**任何字段都可以只传一部分**——没传的保持原值。"""
    p = PROGRESS
    if stage is not None:
        p["stage"] = stage
        p["started"] = time.time()
        p["done"] = 0
        p["total"] = 0
        p["detail"] = ""
    if done is not None:
        p["done"] = int(done)
    if total is not None:
        p["total"] = int(total)
    if detail is not None:
        p["detail"] = str(detail)[:80]
    if run is not None:
        p["run"] = str(run)



def _prog_end():
    """收尾：清 stage/done/total/detail，但**不动 `started`**。

    ⚠️ 原来调 `_prog(stage="")`，而 `_prog` 里 `if stage is not None` 会**把 `started`
    重置成当前时间** —— 结果「刚结束」和「还没开始」在接口上长得一模一样
    （`stage=""` + `elapsed=0`），前端分不清，只能一直显示「准备中」（2026-11-24 用户报）。

    保留 `started` 之后，前端看 `stage` 空但 `elapsed` 有值 = 上一轮已经结束。
    """
    p = PROGRESS
    p["stage"] = ""
    p["done"] = 0
    p["total"] = 0
    p["detail"] = ""



def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")



def _slug(s, n=40):
    """文件名安全化。中文保留（Windows 支持），只去非法字符。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s[:n] or "untitled"



def _dlog(log, msg):
    """有 log 就打，没有就算了——写盘工具被三个地方共用，不能要求都传 log。"""
    if log is None:
        return
    try:
        log(msg)
    except Exception:
        pass



def _try_write(cfg, rel_dir, filename, text, log=None):
    """按 `notes_root` 写文件；写不进就换 `fallback_root`。返回 `(路径, 是否降级)`。

    **为什么要有降级**：某些环境下 exe 写不进 `notes_root`（实测 `PermissionError`，
    同一目录 `python -m patrol` 却能写，根因未查清）。与其整轮白跑，不如落到备用目录。

    **但必须留痕**：降级不是修好了，是绕过去了。所以会打日志，`_write_note` 的调用方
    也会把「降级了几篇」记进账本──**静默降级比失败更糟**，那会让人以为在写笔记库。
    """
    outp = cfg.get("output") or {}
    bases = [b.strip() for b in (outp.get("notes_root"), outp.get("fallback_root"))
             if (b or "").strip()]
    if not bases:
        return "", False
    last = ""
    for i, base in enumerate(bases):
        d = os.path.join(base, rel_dir) if rel_dir else base
        try:
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, filename)
            with io.open(p, "w", encoding="utf-8") as f:
                f.write(text)
            if i > 0:
                _dlog(log, "[降级] %s 写不进，已落到：%s" % (bases[0], p))
            return p, (i > 0)
        except Exception as e:
            last = repr(e)
            if i == 0 and len(bases) > 1:
                _dlog(log, "[写盘] 主目录写不进（%s），改试备用目录" % last[:80])
    _dlog(log, "[写盘失败] %s" % last[:200])
    return "", False
