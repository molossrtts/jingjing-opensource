"""transcribe —— 从 pipeline.py 拆出"""

import io
import json
import os
import re
import time
import urllib.request

from . import config as C
from ._util import _dlog, _now, _prog, _slug, _try_write
from .asr import _run_worker, transcribe_bili
# ⚠️ 这两个在 download.py（拆文件时漏了 import，实测报 `name '_bvid_of' is not defined`）
# —— **`import OK` 不代表函数能用**：模块级 import 不执行函数体，缺的名字要到调用时才炸。
from .download import _bvid_of, _safe_name
from .http import Http
from .store import Store








def _maybe_transcribe(cfg, item, cluster, tier, file_path="", min_tier=2, log=None,
                      budget=None):
    """转写一条内容 → `(字数, 转写稿路径, 失败原因)`。

    三个值分别表示：转出来多少字 / 稿子落在哪 / 为什么没转成（成功时为空串）。
    **失败原因要跟着回去**（2026-11-24 加）：否则账本只会留一个 0，
    界面显示「转过但没出字」，用户分不清是没人声还是取不到音频。

    **为什么返回 None 而不是 0**：`asr_chars` 要区分「没转」和「转了但空」——
    0 和 NULL 在账本里是两件事（2026-11-22）。

    门槛（三道，按顺序）：
      ① `asr.enabled` 开着
      ② `asr.min_tier`（默认 3）：**只有够格的才转**——用户原话「也只有有价值的才转写」。
         medium 是 1.3 倍实时，全转会把一轮拖到几十分钟
      ③ 有本地文件（`file_path`）→ 直接转那个；
         没有的话只有 B站 能走 `transcribe_bili`（它自己下载）
    """
    a = cfg.get("asr") or {}
    if not a.get("enabled"):
        return None, "", ""
    # 档位门槛：没评分肯定不转；低于门槛不转
    try:
        need = int(a.get("min_tier") if a.get("min_tier") is not None else 3)
    except Exception:
        need = 3
    if not tier or int(tier) < need:
        return None, "", ""
    # **每轮最多转几条**（2026-11-23 补）：`asr.max_per_run` 原来只有 B站 源在用，
    # 新加的通用转写绕过了它 —— 3 档内容一多就会一轮连转十几条，把一轮拖到几十分钟。
    if isinstance(budget, dict) and budget.get("left", 0) <= 0:
        return None, "", ""

    # **先判断有没有东西可转**（2026-11-23 修）：
    # 没有可转的东西 ≠ 转了但空。前者返回 None，后者返回 0。
    # 混用会让账本显示「转过但没出字」，而实际是压根没转——
    # 和之前「转写失败被吞成空串」是同一个病。
    has_local = bool(file_path) and os.path.isfile(file_path)
    bv = _bvid_of(item.url or "")
    if not has_local and not bv:
        return None, "", ""

    if isinstance(budget, dict):
        budget["left"] = max(0, int(budget.get("left", 0)) - 1)
    text = ""
    _err = ""
    try:
        if has_local:
            # 本地已经有文件 → 直接喂给 worker
            from .asr import _run_worker
            text = _run_worker(file_path, cfg, log=log) or ""
        else:
            # 没有本地文件：只有 B站 能自己下载再转
            from .asr import transcribe_bili
            text, _err = transcribe_bili(bv, cfg, log=log)
            text = text or ""
    except Exception as e:
        _dlog(log, "[asr] %s：%s" % (item.title[:20], str(e)[:80]))
        return None, "", ("转写异常：%s" % str(e)[:80])

    if not text:
        # 转了但一个字都没出——**存 0，不是 None**，因为「试过了」
        return 0, "", _err

    # 转写稿落盘：和笔记同一个目录体系，文件名带「转写稿」后缀
    outp = cfg.get("output") or {}
    rel = cluster or (item.source or "未分类")
    name = _safe_name("%s %s 转写稿.md" % (
        time.strftime("%Y%m%d", time.localtime()), item.title or "无标题"))
    body = "# %s\n\n来源：%s\n\n%s\n" % (item.title or "", item.url or "", text.strip())
    path, _fbd = _try_write(cfg, rel, name, body, log=log)
    return len(text.strip()), path, ""
