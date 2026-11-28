"""server 侧公共工具：db 路径 / 密钥脱敏 / JSON 提取 / 配置路径读写"""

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

CONFIG_WRITABLE = {"sources", "llm", "judge", "limits", "output", "fetch", "asr",
                   "chat", "write", "auto"}

CHAT_FORBIDDEN = {"write", "auto"}

_ASR_PROBE = {"at": 0.0, "py": None, "pylibs": None, "val": None}


def _db_path(cfg):
    outp = cfg.get("output") or {}
    return outp.get("db") or os.path.join(
        os.path.dirname(outp.get("ledger") or "tmp/x"), "patrol.db")



def _mask_secret(s):
    """**保留前 8 位**再遮蔽——能认出是哪把 key，又不泄露。

    为什么不全打 `***`：有多个 key 时全遮就看不出「改的是哪一个」。
    保留前 8 位是 DSH `secret-mask` 的做法（见它的 README：只改显示、不动原文）。
    """
    s = str(s or "")
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:8] + "…" + "*" * 6



def _redact(cfg):
    """把看起来像密钥的字段打码。**返回值是副本，不改原配置。**

    ⚠️ 只改**显示**：调用方拿它回显 / 拼系统提示，真值仍在 cfg 里。
    """
    out = json.loads(json.dumps(cfg, ensure_ascii=False))
    for src in out.get("sources") or []:
        if src.get("cookie"):
            src["cookie"] = _mask_secret(src["cookie"])
    # ⚠️ 三块都要打：`judge.api_key` 也会被拼进系统提示发给模型，
    # 只打 chat 的会让判档 key 明文外发（2026-11-21 单测抓到的）。
    for block in ("chat", "judge", "llm"):
        b = out.get(block)
        if isinstance(b, dict) and b.get("api_key"):
            b["api_key"] = _mask_secret(b["api_key"])
    return out



# ── 对话动作：只允许「单个字段」的修改 ──

def _extract_json(text):
    """从模型回复里挖出一个 JSON 对象。挖不到抛 ValueError。

    ⚠️ **不能只取「第一个 { 到最后一个 }」**（2026-11-28 改）：
    模型偶尔会在 JSON 前后夹带说明文字，或者返回两个对象
    （「我改好了：{\"a\":1} 顺带也改了 {\"b\":2}」）。那种情况下
    首尾拼接会得到一个非法 JSON，`json.loads` 直接抛异常，
    而真实原因（「它返回了两段」）被异常信息盖住。

    改用 `raw_decode` 从每个 `{` 位置尝试解析：**第一个能成功解析的对象就是答案**。
    """
    t = (text or "").strip()
    if t.startswith("```"):
        parts = t.split("\n", 1)
        t = parts[1] if len(parts) > 1 else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]

    dec = json.JSONDecoder()
    # 从每个 { 尝试；成功即返回（第一个就够——模型通常把要的放在最前）
    idx = t.find("{")
    while idx >= 0:
        try:
            obj, _end = dec.raw_decode(t, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = t.find("{", idx + 1)

    raise ValueError("no json object")



def _parse_path(path):
    """'sources[2].keyword' → ['sources', 2, 'keyword']。不合法返回 None。"""
    import re
    if not isinstance(path, str) or not path.strip():
        return None
    out = []
    for part in path.strip().split("."):
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)((?:\[\d+\])*)$", part)
        if not m:
            return None
        out.append(m.group(1))
        out.extend(int(n) for n in re.findall(r"\[(\d+)\]", m.group(2)))
    return out



def _get_at(root, tokens):
    """→ (值, 是否存在)。"""
    cur = root
    for t in tokens:
        if isinstance(t, int):
            if not isinstance(cur, list) or t >= len(cur):
                return None, False
            cur = cur[t]
        else:
            if not isinstance(cur, dict) or t not in cur:
                return None, False
            cur = cur[t]
    return cur, True



def _set_at(root, tokens, value):
    """就地写。**父路径必须已存在**（不允许凭空造字段）。"""
    cur = root
    for t in tokens[:-1]:
        if isinstance(t, int):
            if not isinstance(cur, list) or t >= len(cur):
                return False
            cur = cur[t]
        else:
            if not isinstance(cur, dict) or t not in cur:
                return False
            cur = cur[t]
    last = tokens[-1]
    if isinstance(last, int):
        if not isinstance(cur, list) or last >= len(cur):
            return False
        cur[last] = value
        return True
    if not isinstance(cur, dict):
        return False
    cur[last] = value
    return True
