# -*- coding: utf-8 -*-
"""ASR 降级路径验收——**离线跑，不需要 faster-whisper，不花 API 钱**。

为什么验收的是「降级」而不是「真的转出文字」：
- 真转写要有 faster-whisper + 模型 + ffmpeg，**别人机器上没有**，放进自动验收永远不会绿
- 而「没装的时候不崩、不拖慢」才是这个功能对所有用户都必须成立的承诺

真转写单独手动验一次即可（README 里写了怎么开）。

用法：python verify-asr.py [tools 目录]
退出码：0 全过 / 1 有失败
"""
import os
import sys
import time

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol import asr  # noqa: E402

BVID = "BV1wKH36sEnL"   # 任意公开短视频；只是喂给「取音频」那条路，不要求转出结果
fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


print("== ASR 降级路径 ==")

t0 = time.time()
# ⚠️ `transcribe_bili` 自 2026-11-24 起返回 `(文本, 失败原因)` 二元组，
# 不再是单个字符串 —— 这里和下面几处都要按二元组解。
r, _e = asr.transcribe_bili(BVID, {"asr": {"enabled": False}})
dt = time.time() - t0
check("enabled=False → 完全不碰", r == "" and dt < 1.0, "%.2fs" % dt)

r, _e = asr.transcribe_bili(BVID, {})
check("没有 asr 配置 → 不碰", r == "")

cfg = {
    "asr": {"enabled": True, "python": sys.executable,
            "max_seconds": 15, "timeout": 90, "max_per_run": 1},
    "fetch": {"timeout": 20},
    "output": {"ledger": os.path.join(os.environ.get("TEMP", "."), "patrol-asr-test.jsonl")},
}
try:
    r, _e = asr.transcribe_bili(BVID, cfg)
    check("enabled=True 不抛异常", isinstance(r, str),
          ("有文本 %d 字" % len(r)) if r else "空（降级，没装 faster-whisper）：%s" % (_e or "无原因"))
except Exception as e:
    check("enabled=True 不抛异常", False, repr(e))

check("ffmpeg 可找到", bool(asr._ffmpeg(cfg)), asr._ffmpeg(cfg) or "找不到")
check("缓存目录可建", os.path.isdir(asr.cache_dir(cfg)), asr.cache_dir(cfg))

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
