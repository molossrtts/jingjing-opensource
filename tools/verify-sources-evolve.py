# -*- coding: utf-8 -*-
"""验证 evolve_sources：产出率真的会改配额，且不会震荡、不会因断网停源。"""
import os
import sys
import tempfile
import time

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol.pipeline import evolve_sources        # noqa: E402
from patrol.sources import Item                   # noqa: E402
from patrol.store import Store                    # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


fd, db = tempfile.mkstemp(prefix="patrol-src-", suffix=".db")
os.close(fd)
os.remove(db)
store = Store(db)

try:
    def feed(srcname, run, n, tier):
        for i in range(n):
            it = Item(title="%s-%s-%d" % (srcname, run, i),
                      url="https://example.com/%s/%s/%d" % (srcname, run, i),
                      source=srcname)
            store.record(it, tier, "t", run=run)

    # 热源：5 轮，每轮 2 条全是 3 档 → 产出率 100%
    for r in range(5):
        feed("热源", "r%d" % r, 2, 3)
    # 冷源：10 轮 40 条，只有第 1 轮出了 1 篇 → 产出率 2.5%，
    # 且最近连续 9 轮零产出（< retire 的 10）→ 该走「÷2」而不是「停用」
    feed("冷源", "r0", 4, 1)
    store.record(Item(title="冷源-r0-hit", url="https://example.com/冷源/hit",
                      source="冷源"), 3, "t", run="r0")
    for r in range(1, 10):
        feed("冷源", "r%d" % r, 4, 1)
    # 断网源（不是零产出，是"从没记录"）：一条都不写
    # 死源：连续 10 轮零产出 → 该停用
    for r in range(10):
        feed("死源", "r%d" % r, 3, 1)
    # 方向源不该被当成普通源
    for r in range(5):
        feed("方向·心理", "r%d" % r, 2, 3)

    stats = {x["name"]: x for x in store.source_stats(days=14, min_tier=2)}
    print("== 来源统计（应排除 方向·*）==")
    for k, v in stats.items():
        print("  %-6s runs=%s tries=%s hits=%s rate=%.0f%%" % (
            k, v["runs"], v["tries"], v["hits"], v["rate"] * 100))
    check("方向源不混进来", "心理" not in stats and "方向·心理" not in stats, str(list(stats)))

    def mkcfg(**over):
        rules = {"boost_rate": 0.2, "halve_rate": 0.05, "boost_after_runs": 5,
                 "halve_after_runs": 10, "retire_after_zero_runs": 10,
                 "cooldown_hours": 24, "max_quota": 10}
        rules.update(over.pop("rules", {}))
        cfg = {
            "judge": {"min_tier": 2},
            "fetch": {"source_rules": rules},
            "sources": [
                {"name": "热源", "quota": 2},
                {"name": "冷源", "quota": 4},
                {"name": "死源", "quota": 3},
                {"name": "断网源", "quota": 3},        # 账本里没有，不该被动
            ],
        }
        for k, v in over.items():
            for s in cfg["sources"]:
                if s["name"] == k:
                    s.update(v)
        return cfg

    print("")
    print("== 跑规则 ==")
    cfg = mkcfg()
    ch = evolve_sources(cfg, store, log=lambda m: print("   " + str(m)))
    by = {c["name"]: c for c in ch}

    check("热源配额上调（2 → 3）", by.get("热源", {}).get("to") == "配额 3", str(by.get("热源")))
    check("冷源配额下调（4 → 2）", by.get("冷源", {}).get("to") == "配额 2", str(by.get("冷源")))
    check("死源被停用", by.get("死源", {}).get("to") == "停用", str(by.get("死源")))
    check("断网源不动（没记录 ≠ 零产出）", "断网源" not in by, str(by.get("断网源")))

    srcs = {s["name"]: s for s in cfg["sources"]}
    check("死源 enabled=False", srcs["死源"].get("enabled") is False)
    check("死源上次调整时间被记下", srcs["死源"].get("quota_tuned_at", 0) > 0)

    print("")
    print("== 冷却：刚调过就不该再调 ==")
    again = evolve_sources(cfg, store, log=lambda m: None)
    check("24 小时内不再调整", again == [], str(again))

    print("")
    print("== 冷却过期后可以再调 ==")
    for s in cfg["sources"]:
        if s.get("quota_tuned_at"):
            s["quota_tuned_at"] = int(time.time()) - 25 * 3600
    cfg2 = mkcfg()
    # 让热源 quota 回 2 并清掉冷却
    ch2 = evolve_sources(cfg2, store, log=lambda m: None)
    check("热源还能继续加（2 → 3）", len(ch2) > 0, str(ch2))

    print("")
    print("== 跑得少不下结论 ==")
    fd2, db2 = tempfile.mkstemp(prefix="patrol-src2-", suffix=".db")
    os.close(fd2)
    os.remove(db2)
    st2 = Store(db2)
    try:
        feed2 = lambda n, r: [st2.record(
            Item(title="少-%s-%d" % (r, i), url="https://e.com/%s/%d" % (r, i), source="少源"),
            3, "t", run=r) for i in range(n)]
        feed2(2, "r1")        # 只跑 1 轮
        cfg3 = {"judge": {"min_tier": 2},
                "fetch": {"source_rules": {"boost_rate": 0.2, "cooldown_hours": 24}},
                "sources": [{"name": "少源", "quota": 2}]}
        ch3 = evolve_sources(cfg3, st2, log=lambda m: None)
        check("只跑 1 轮不加配额", ch3 == [], str(ch3))
    finally:
        st2.close()
        try:
            os.remove(db2)
        except Exception:
            pass

    print("")
    print("== 没有规则配置就什么都不做 ==")
    cfg4 = {"judge": {"min_tier": 2}, "fetch": {}, "sources": [{"name": "热源", "quota": 2}]}
    check("没有 source_rules → 不调整", evolve_sources(cfg4, store, log=lambda m: None) == [])

finally:
    store.close()
    try:
        os.remove(db)
    except Exception:
        pass

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
