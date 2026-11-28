# -*- coding: utf-8 -*-
"""验证巡检日报：生成内容对不对、没产物时会不会假生成、幂等吗。"""
import io
import os
import shutil
import sys
import tempfile
import time

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol.pipeline import daily_report, maybe_daily_report   # noqa: E402
from patrol.sources import Item                                # noqa: E402
from patrol.store import Store                                 # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


work = tempfile.mkdtemp(prefix="patrol-report-")
db = os.path.join(work, "patrol.db")
out = os.path.join(work, "notes")
store = Store(db)


def feed(src, run, n, tier, cluster="", note=""):
    for i in range(n):
        it = Item(title="%s-%s-%d" % (src, run, i),
                  url="https://example.com/%s/%s/%d" % (src, run, i), source=src)
        store.record(it, tier, "t", note_path=note, cluster=cluster, run=run)


try:
    # 造昨天的数据：把 ts 改成昨天 —— record 里写的是 now，直接改库
    feed("GitHub Trending", "r1", 3, 3, cluster="技术工具", note=os.path.join(out, "a.md"))
    feed("GitHub Trending", "r2", 2, 2, cluster="技术工具")
    feed("少数派", "r1", 4, 1)
    feed("方向·心理", "r1", 2, 3, cluster="心理")

    yesterday = int(time.time()) - 86400
    store._db.execute("UPDATE ledger SET ts=?", (yesterday,))
    store._db.commit()

    ymd = time.strftime("%Y-%m-%d", time.localtime(yesterday))

    print("== 有数据 → 生成 ==")
    path, text = daily_report({"output": {"notes_root": out}, "judge": {"min_tier": 2}},
                             store, log=lambda m: None, day=ymd)
    check("生成了文件", bool(path) and os.path.exists(path), path)
    if path:
        check("落在 _日报 下", "_日报" in path and path.endswith(ymd + ".md"), path)
        body = io.open(path, encoding="utf-8").read()
        check("有标题", ("巡检日报 " + ymd) in body)
        check("写了笔记数（只有 3 条带 note_path）", "| 写了笔记 | 3 篇 |" in body,
              " / ".join([l for l in body.splitlines() if "写了笔记" in l]))
        check("各簇产出有技术工具", "技术工具" in body)
        check("来源表现有 GitHub Trending", "GitHub Trending" in body)
        check("值得看里有 3 档条目", "3 档" in body)
        check("产出率为 0 的源也列出", "少数派" in body)

    print("")
    print("== 没配目录 → 不生成（不丢临时目录假装写了）==")
    p2, _t = daily_report({"output": {}, "judge": {"min_tier": 2}}, store, log=lambda m: None, day=ymd)
    check("空目录返回空路径", p2 == "", p2)

    print("")
    print("== 那天没数据 → 不生成空日报 ==")
    p3, _t3 = daily_report({"output": {"notes_root": out}, "judge": {"min_tier": 2}},
                           store, log=lambda m: None, day="2000-01-01")
    check("无数据不生成", p3 == "", p3)

    print("")
    print("== 判了但一篇没写 → 日报要明确警告 ==")
    out2 = os.path.join(work, "notes2")
    db2 = os.path.join(work, "p2.db")
    st2 = Store(db2)
    try:
        feed2 = lambda: [st2.record(Item(title="x%d" % i, url="https://e.com/%d" % i,
                                         source="S"), 3, "t", run="r1") for i in range(3)]
        feed2()
        st2._db.execute("UPDATE ledger SET ts=?", (yesterday,))
        st2._db.commit()
        p4, t4 = daily_report({"output": {"notes_root": out2}, "judge": {"min_tier": 2}},
                              st2, log=lambda m: None, day=ymd)
        check("生成了", bool(p4), p4)
        check("有「一篇笔记都没写」警告", "一篇笔记都没写" in t4)
    finally:
        st2.close()
        try:
            os.remove(db2)
        except Exception:
            pass

    print("")
    print("== 幂等：已有日报就跳过 ==")
    cfg = {"output": {"notes_root": out, "report_hour": 0, "daily_report": True},
           "judge": {"min_tier": 2}}
    # 前面测生成时已经写过一份，先删掉才能测「第一次会写」
    stale = os.path.join(out, "_日报", time.strftime("%Y-%m-%d", time.localtime(yesterday)) + ".md")
    if os.path.exists(stale):
        os.remove(stale)
    got = maybe_daily_report(cfg, store, log=lambda m: None)
    check("第一次会写（昨天数据在）", bool(got), got)
    got2 = maybe_daily_report(cfg, store, log=lambda m: None)
    check("第二次跳过", got2 == "", got2)

    print("")
    print("== 关掉开关就不写 ==")
    cfg_off = {"output": {"notes_root": out, "report_hour": 0, "daily_report": False},
               "judge": {"min_tier": 2}}
    check("daily_report=False → 不生成", maybe_daily_report(cfg_off, store, log=lambda m: None) == "")

    # ── 跨天边界（2026-11-26 加）──
    # 起因：我在 11-25 体检时记过一条「巡检日报凌晨跨天会失败 1 项」，
    # 但那是**推断**，从没实证。这次真做了一次边界测试，发现 `daily_report`
    # 的时间计算是对的（用「今天 00:00 减 86400」算昨天）。
    # 所以把边界**变成永久检查项** —— 以后有人改时间逻辑，这里会红。
    print("")
    print("== 跨天边界：昨天零点 / 昨天末刻算昨天，今天零点不算 ==")
    db3 = os.path.join(work, "p3.db")
    out3 = os.path.join(work, "notes3")
    st3 = Store(db3)
    try:
        _t = time.localtime()
        _y0 = int(time.mktime((_t.tm_year, _t.tm_mon, _t.tm_mday, 0, 0, 0, 0, 0, -1)))
        _edges = [("昨天零点", _y0 - 86400), ("昨天末刻", _y0 - 1), ("今天零点", _y0)]
        for _name, _ts in _edges:
            _it = Item(title=_name, url="https://e.com/edge/%s" % _name, source="边界")
            st3.record(_it, 3, "t", run="r")
            st3._db.execute("UPDATE ledger SET ts=? WHERE url=?", (_ts, _it.url))
        st3._db.commit()
        _p3, _t3 = daily_report({"output": {"notes_root": out3}, "judge": {"min_tier": 2}},
                                st3, log=lambda m: None)
        check("边界数据能生成日报", bool(_p3), _p3)
        check("包含「昨天零点」", "昨天零点" in _t3)
        check("包含「昨天末刻」", "昨天末刻" in _t3)
        check("**不含**「今天零点」", "今天零点" not in _t3)
    finally:
        st3.close()
        try:
            os.remove(db3)
        except Exception:
            pass

finally:
    store.close()
    shutil.rmtree(work, ignore_errors=True)

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
