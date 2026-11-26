"""后台自动跑：定时循环 + 时间窗判断"""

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
from ._base import CHAT_FORBIDDEN, CONFIG_WRITABLE, _redact
from .pipeline import run_once


def _auto_loop(stop):
    """自动跑一轮（抓取 + 判档）。

    **每 15 秒重读一次配置**，而不是 sleep 整段间隔——这样在界面上关掉它，
    下一两个 tick 就停，不用等睡满 30 分钟。

    超额（今天跑满 max_per_day）就等，不重置计数——重置等于没有上限。
    """
    last = 0.0
    _loaded_last = False        # `last` 是否已从状态文件恢复过（见下面的说明）
    while not stop.is_set():
        try:
            cfg = C.load()
            a = cfg.get("auto") or {}
            if not a.get("enabled"):
                stop.wait(15)
                continue
            # **重启后要从状态文件恢复 `last`**（2026-11-26 修的真 bug）：
            # 原来 `last` 是纯内存变量，重启后归 0 —— 而 `time.time() - 0` 是个巨大的数，
            # 「还没到间隔」永远为假 → **每次重启都立刻跑一轮**。
            # 后果很实在：一天重启 20 多次的话，40 次的日额度会被吃掉一半。
            # 2026-11-26 实测就是 40 次在 5.7 小时内跑完（每 8.5 分钟一次，配置是 15 分钟），
            # 导致早上 5:42 就用光额度、整个白天 auto 不动。
            # 状态文件里本来就有 `last` 字段，只是从来没人读它。
            if not _loaded_last:
                _loaded_last = True
                last = float(_auto_read_state(cfg).get("last") or 0)
            # 时间窗：不在时段内就等着，**但别把它算成一轮**（不计入 max_per_day）
            if not _in_window(a):
                stop.wait(60)
                continue
            interval = max(5, int(a.get("interval_minutes") or 30)) * 60
            if time.time() - last < interval:
                stop.wait(15)
                continue
            st = _auto_read_state(cfg)
            cap = int(a.get("max_per_day") or 24)
            if int(st.get("count") or 0) >= cap:
                stop.wait(60)
                continue
            log = lambda m: None  # noqa: E731  自动跑不刷屏
            run_once(cfg, log=log)
            st["count"] = int(st.get("count") or 0) + 1
            st["last"] = int(time.time())
            _auto_write_state(cfg, st)
            last = time.time()
        except Exception:
            stop.wait(60)      # 出过一次错别原地重试，等一分钟



def _auto_state_file(cfg):
    outp = cfg.get("output") or {}
    p = outp.get("db") or outp.get("ledger") or "tmp/x"
    return os.path.join(os.path.dirname(p) or ".", "auto-state.json")



def _auto_read_state(cfg):
    today = time.strftime("%Y-%m-%d")
    try:
        with open(_auto_state_file(cfg), encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("date") != today:
        return {"date": today, "count": 0}
    return st



def _auto_write_state(cfg, st):
    try:
        with open(_auto_state_file(cfg), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass



def _in_window(a, now=None):
    """现在在不在自动跑的时间窗内。`window` 为空 → 永远在（不限时段）。

    格式 `HH:MM-HH:MM`。**支持跨夜**：`22:00-07:00` 是晚 10 点到早 7 点。
    解析失败一律当成「不限」——**配置写错不该让自动跑彻底停摆**，
    那会让人以为程序坏了（宁可按原样跑，也不要静默不跑）。
    """
    raw = str((a or {}).get("window") or "").strip()
    if not raw:
        return True
    try:
        left, _, right = raw.partition("-")
        sh, sm = [int(x) for x in left.strip().split(":")]
        eh, em = [int(x) for x in right.strip().split(":")]
        s_min, e_min = sh * 60 + sm, eh * 60 + em
    except Exception:
        return True

    t = now or time.localtime()
    cur = t.tm_hour * 60 + t.tm_min
    if s_min == e_min:
        return True                      # 起止相同 → 全天
    if s_min < e_min:
        return s_min <= cur < e_min      # 正常窗口 [起, 止)
    return cur >= s_min or cur < e_min   # 跨夜



def _chat_system_prompt(cfg):
    """给模型的系统提示：配置摘要（脱敏）+ 可改范围 + 动作格式。

    末尾会拼上 `chat.system` ——那是**用户的额外要求**（口味/话说短点之类），
    不能让它覆盖上面这套格式约束，覆盖了对话就改不动配置了。
    """
    show = _redact(cfg)
    base = (
        "你是「千里目」的配置管理助手。用户用自然语言提出修改或提问，"
        "你只输出一个 JSON 对象，不要任何解释文字。\n\n"
        "当前配置（已脱敏）：\n"
        + json.dumps(show, ensure_ascii=False, indent=1) + "\n\n"
        "可修改的顶层键：" + ", ".join(sorted(CONFIG_WRITABLE - CHAT_FORBIDDEN)) + "\n"
        "路径写法：点号 + 数组下标，例如 sources[2].keyword、judge.max_tokens、limits.max_items_per_run\n\n"
        "输出格式（三选一）：\n"
        '1) 改配置：{"action":"set_config","path":"<路径>","value":<新值>,"reply":"<一句话说明>"}\n'
        '2) 只回答：{"action":"none","reply":"<回答>"}\n\n'
        "规则：\n"
        "- 只能改配置里已经存在的字段，不要新建字段\n"
        "- value 的类型必须和原字段一致（数字对数字、字符串对字符串）\n"
        "- 用户说不清改哪个、改成什么 → 用 action=none 反问，不要猜\n"
        "- 你不能触发抓取或判档，也不能执行命令\n"
    )
    extra = str(((cfg or {}).get("chat") or {}).get("system") or "").strip()
    if extra:
        base += "\n用户的额外要求（只影响说话方式，不改变上面的输出格式）：\n" + extra + "\n"
    return base
