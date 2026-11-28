# -*- coding: utf-8 -*-
"""验证 evolve_pool 真的按 pool_rules 升降方向 —— 造账本、跑规则、断言结果。"""
import os
import sys
import tempfile

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol import config as C            # noqa: E402
from patrol.pipeline import evolve_pool, prune_retired_directions   # noqa: E402
from patrol.sources import Item           # noqa: E402
from patrol.store import Store            # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


fd, db = tempfile.mkstemp(prefix="patrol-evolve-", suffix=".db")
os.close(fd)
os.remove(db)

store = Store(db)
try:
    def feed(dirname, run, n, tier):
        for i in range(n):
            it = Item(title="%s-%s-%d" % (dirname, run, i),
                      url="https://example.com/%s/%s/%d" % (dirname, run, i),
                      source="方向·" + dirname)
            store.record(it, tier, "test", run=run)

    # 冷方向：连续 3 轮零产出（tier=1 低于 min_tier=2）
    for r in ("r1", "r2", "r3"):
        feed("冷方向", r, 2, 1)
    # 热方向：2 轮都有产出
    for r in ("r1", "r2"):
        feed("热方向", r, 2, 3)
    # 观察方向：连续 5 轮零产出
    for r in ("r1", "r2", "r3", "r4", "r5"):
        feed("观察方向", r, 1, 1)
    # 候选方向：试用期出了 2 篇
    for r in ("r1", "r2"):
        feed("候选方向", r, 1, 3)
    # 没跑过的方向：只在池里，账本里没有
    pass

    stats = {s["name"]: s for s in store.direction_stats(days=14, min_tier=2)}
    print("== 统计 ==")
    for k in ("冷方向", "热方向", "观察方向", "候选方向"):
        s = stats.get(k)
        print("  %-6s runs=%s tries=%s hits=%s zero_streak=%s" % (
            k, s and s["runs"], s and s["tries"], s and s["hits"], s and s["zero_streak"]))
    check("冷方向 zero_streak=3", stats.get("冷方向", {}).get("zero_streak") == 3,
          str(stats.get("冷方向")))
    check("热方向 hits=4", stats.get("热方向", {}).get("hits") == 4)
    check("观察方向 zero_streak=5", stats.get("观察方向", {}).get("zero_streak") == 5)

    cfg = {
        "judge": {"min_tier": 2},
        "fetch": {
            "directions": ["冷方向", "热方向", "没跑过"],
            "pool_rules": {"demote_after_zero": 3, "retire_after_zero": 5,
                           "promote_after_ok": 2},
            "direction_pool": [
                {"name": "冷方向", "level": "main", "weight": 1},
                {"name": "热方向", "level": "main", "weight": 2},
                {"name": "观察方向", "level": "observe", "weight": 1},
                {"name": "候选方向", "level": "candidate", "weight": 1},
                {"name": "没跑过", "level": "main", "weight": 1},
            ],
        },
    }
    print("")
    print("== 跑规则 ==")
    changes = evolve_pool(cfg, store, log=lambda m: print("   " + str(m)))
    by = {c["name"]: c for c in changes}

    check("冷方向 main → observe", by.get("冷方向", {}).get("to") == "observe")
    check("观察方向 observe → retired", by.get("观察方向", {}).get("to") == "retired")
    check("候选方向 candidate → main", by.get("候选方向", {}).get("to") == "main")
    check("热方向不动（有产出）", "热方向" not in by)
    check("没跑过的不动（查不到记录 ≠ 零产出）", "没跑过" not in by,
          "新加的方向被立刻判死就糟了")

    pool = {d["name"]: d for d in cfg["fetch"]["direction_pool"]}
    check("观察方向被标 retired", pool["观察方向"].get("retired") is True)
    check("冷方向变成 observe", pool["冷方向"].get("level") == "observe")

    print("")
    print("== 停用的方向要从抓取列表摘掉 ==")
    pruned = prune_retired_directions(cfg, log=lambda m: print("   " + str(m)))
    check("观察方向被摘出 directions", "观察方向" not in cfg["fetch"]["directions"],
          str(cfg["fetch"]["directions"]))
    check("其余方向保留", cfg["fetch"]["directions"] == ["冷方向", "热方向", "没跑过"],
          str(cfg["fetch"]["directions"]))

    print("")
    print("== 幂等：再跑一次不该重复变更 ==")
    again = evolve_pool(cfg, store, log=lambda m: None)
    check("第二次无新变更", again == [], str(again))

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
