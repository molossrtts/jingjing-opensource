# -*- coding: utf-8 -*-
"""数据源与配置兼容性验收——**离线跑，一个请求都不发**。

为什么要有这一项：`verify-exe.ps1` 的「真实抓取」用的是 init 生成的**全新默认配置**
（默认只有 2 个源）。验收从来只覆盖「新用户第一次打开」，
**不覆盖「老用户带着 22 个源升级上来」**——而升级恰恰最容易踩格式。

⚠️ 测的是 `config.load()`，不是单独的 `_normalize()`：
补默认值靠 `_merge(DEFAULTS, user)`，`_normalize` 只补 merge 补不了的东西
（列表元素里的字段）。只测 `_normalize` 会全部误报。

用法：python verify-sources.py [tools 目录]
"""
import io
import json
import os
import sys
import tempfile

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol import config as C            # noqa: E402
from patrol.sources import known_types, make_source, sniff_type   # noqa: E402

fails = []
_tmp_files = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


def load_cfg(obj, tag):
    """写一份临时配置，走真实的 load()，返回 (cfg, 错误)"""
    fd, p = tempfile.mkstemp(prefix="patrol-cfg-" + tag + "-", suffix=".json")
    os.close(fd)
    _tmp_files.append(p)
    io.open(p, "w", encoding="utf-8").write(json.dumps(obj, ensure_ascii=False))
    try:
        return C.load(p), ""
    except Exception as e:
        return None, repr(e)[:120]


print("== 数据源构造（不联网）==")

for t in known_types():
    src = make_source({"name": "x-" + t, "type": t, "url": "https://example.com",
                       "keyword": "test", "mid": 1})
    check("类型 %-5s 能构造" % t, src is not None,
          "" if src else "make_source 返回 None → 该类型没注册或构造抛错")

try:
    bad = make_source({"name": "x", "type": "no-such-type", "url": "https://example.com"})
    check("未知类型返回 None（不抛异常）", bad is None)
except Exception as e:
    check("未知类型返回 None（不抛异常）", False, "抛了：" + repr(e)[:80])

try:
    blank = make_source({"name": "空白", "type": "auto", "url": ""})
    check("自动类型 + 空地址 → None（跳过，不报错）", blank is None)
except Exception as e:
    check("自动类型 + 空地址 → None（跳过，不报错）", False, "抛了：" + repr(e)[:80])

try:
    nohttp = make_source({"name": "自动", "type": "auto", "url": "https://example.com"}, http=None)
    check("自动类型 + 无 http 客户端 → None", nohttp is None)
except Exception as e:
    check("自动类型 + 无 http 客户端 → None", False, "抛了：" + repr(e)[:80])

try:
    notype = make_source({"name": "无类型", "url": ""})
    check("缺 type 字段 → None（不崩）", notype is None)
except Exception as e:
    check("缺 type 字段 → None（不崩）", False, "抛了：" + repr(e)[:80])

check("sniff_type 可导入", callable(sniff_type))


print("")
print("== 老配置升级（走真实 config.load）==")

# 一份「很久以前」的配置：没有 note_mode、没有 llm、池子没有 level/weight
old = {
    "sources": [
        {"name": "老源", "type": "rss", "url": "https://example.com/feed", "quota": 2},
        {"name": "军事政策（已降级）", "type": "rss", "url": "https://example.com/a", "quota": 1},
        {"name": "空白源", "type": "auto", "url": ""},
    ],
    "fetch": {
        "directions": ["缺氧", "心理"],
        "direction_pool": [
            {"name": "缺氧", "keywords": ["缺氧"], "weight": 3},
            {"name": "军事政策（已降级）", "keywords": ["军事"], "weight": 2},
        ],
        "pool_rules": {},
    },
    "output": {"notes_root": ""},          # ← 老版本只有这一项
    "judge": {"api": "deepseek", "model": "deepseek-chat"},
}

cfg, err = load_cfg(old, "old")
check("老配置能 load（不崩）", cfg is not None, err)

if cfg:
    check("sources 条数不变（3）", len(cfg.get("sources") or []) == 3,
          "现在 %d 条" % len(cfg.get("sources") or []))

    pool = (cfg.get("fetch") or {}).get("direction_pool") or []
    check("方向池每条都有 level", bool(pool) and all("level" in p for p in pool),
          "缺 level 的会全落主池")
    check("方向池每条都有 weight", bool(pool) and all("weight" in p for p in pool))
    obs = [p for p in pool if p.get("level") == "observe"]
    check("老名字带后缀也认得出观察池", len(obs) == 1,
          "期望 1 条 observe，实际 %d 条（包含匹配失效？）" % len(obs))

    outp = cfg.get("output") or {}
    check("output.note_mode 被补上（分档写笔记依赖它）",
          isinstance(outp.get("note_mode"), dict), repr(outp.get("note_mode")))
    check("output.download_video 有默认值", "download_video" in outp,
          repr(outp.get("download_video")))
    check("output.video_min_tier 有默认值", "video_min_tier" in outp)

    check("asr 块是 dict（老配置没有该块）", isinstance(cfg.get("asr"), dict),
          type(cfg.get("asr")).__name__)
    check("auto 块是 dict", isinstance(cfg.get("auto"), dict))
    check("limits 块是 dict", isinstance(cfg.get("limits"), dict))
    check("llm 块是 dict", isinstance(cfg.get("llm"), dict))
    check("fetch.proxy 字段存在（老配置没有）", "proxy" in (cfg.get("fetch") or {}))


print("")
print("== 坏配置（手改坏了）不能静默吞 ==")
bad_cfg = {"sources": [], "asr": None, "auto": None, "limits": None}
cfg2, err2 = load_cfg(bad_cfg, "bad")
check("含 null 块的配置：load 不抛异常", cfg2 is not None, err2)
if cfg2:
    # 已知行为：_merge 会用 None 覆盖默认 dict。这不算崩，但调用方必须写
    # `cfg.get("asr") or {}`。这里只记事实，不判失败。
    got = type(cfg2.get("asr")).__name__
    print("  [INFO] asr=None 覆盖后的实际类型：%s（调用方靠 `or {}` 兜底）" % got)


print("")
print("== --config 真的生效（set_user_file → load 读的必须是它）==")
# 2026-11-22 踩过：--config 是 argparse 参数，但 cmd_serve **根本没读它**，
# 表现是「用 --config 启动，读的还是 exe 旁边那份配置」——那份在重新打包后是空的。
_cfg_body = {"sources": [{"name": "来自指定配置", "type": "rss",
                          "url": "https://example.com/f", "quota": 1}],
             "output": {"notes_root": r"D:\被指定的目录"}}
_c2, _err2 = load_cfg(_cfg_body, "override")
check("（准备）临时配置能 load", _c2 is not None, _err2)
_target = [p for p in _tmp_files if "override" in p]
if _target and _c2 is not None:
    try:
        C.set_user_file(_target[-1])
        got = C.load()
        check("set_user_file 之后 load() 读的是指定文件",
              len(got.get("sources") or []) == 1, str(len(got.get("sources") or [])))
        check("指定文件里的值生效",
              (got.get("output") or {}).get("notes_root") == r"D:\被指定的目录",
              repr((got.get("output") or {}).get("notes_root")))
    finally:
        C.set_user_file(None)
    after = C.load()
    check("清掉覆盖后回到默认配置", len(after.get("sources") or []) != 1,
          "现在 %d 个源" % len(after.get("sources") or []))

for p in _tmp_files:
    try:
        os.remove(p)
    except Exception:
        pass

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
