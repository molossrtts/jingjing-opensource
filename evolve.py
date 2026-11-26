"""evolve —— 从 pipeline.py 拆出"""

import io
import json
import os
import re
import time
import urllib.request

from . import config as C
from ._util import _dlog, _now, _prog, _slug, _try_write
from .http import Http
from .store import Store



def evolve_pool(cfg, store, log=print, days=14):
    """按 `fetch.pool_rules` **自动升降方向** —— 旧流程里这三条规则写在文档里靠人执行，
    这里接进每轮末尾，让它自己算。

    规则（阈值都可调）：
    - 主池 `main`          连续 `demote_after_zero` 轮零产出 → 降 `observe`
    - 观察池 `observe`     恢复产出 ≥ `promote_after_ok` 篇  → 回 `main`
    - 观察池 `observe`     连续 `retire_after_zero` 轮零产出  → 标 `retired`（**不删，留记录**）
    - 候选池 `candidate`   产出 ≥ `promote_after_ok` 篇      → 转正 `main`

    ⚠️ **「没跑过」不等于「零产出」**：账本里查不到这个方向就跳过，不降级。
    否则新加进去、还没轮到跑的方向会被立刻判死。

    返回变更列表 `[{name, from, to, why}]`；没变化返回 `[]`。
    """
    fc = cfg.get("fetch") or {}
    pool = fc.get("direction_pool")
    if not pool:
        return []
    rules = fc.get("pool_rules") or {}
    demote = int(rules.get("demote_after_zero") or 3)
    retire = int(rules.get("retire_after_zero") or 5)
    promote = int(rules.get("promote_after_ok") or 2)
    min_tier = int(((cfg.get("judge") or {}).get("min_tier")) or 2)

    try:
        stats = {s["name"]: s for s in store.direction_stats(days=days, min_tier=min_tier)}
    except Exception as e:
        log("[pool] 统计方向表现失败：%r" % e)
        return []
    if not stats:
        return []

    changes = []
    for d in pool:
        nm = str(d.get("name") or "").strip()
        st = stats.get(nm)
        if not st:
            continue
        lvl = str(d.get("level") or "main")
        hits, zero = int(st["hits"]), int(st["zero_streak"])

        if lvl == "main":
            if zero >= demote:
                d["level"] = "observe"
                changes.append({"name": nm, "from": "main", "to": "observe",
                                "why": "连续 %d 轮零产出（跑过 %d 轮 / 出 %d 篇）"
                                       % (zero, st["runs"], hits)})
        elif lvl == "observe":
            if d.get("retired"):
                continue         # 已停用：别每轮重复记一次「observe → retired」
            if hits >= promote:
                d["level"] = "main"
                d["retired"] = False
                changes.append({"name": nm, "from": "observe", "to": "main",
                                "why": "恢复产出 %d 篇" % hits})
            elif zero >= retire:
                d["retired"] = True
                changes.append({"name": nm, "from": "observe", "to": "retired",
                                "why": "连续 %d 轮仍是零（跑过 %d 轮）" % (zero, st["runs"])})
        elif lvl == "candidate":
            if hits >= promote:
                d["level"] = "main"
                d["retired"] = False
                changes.append({"name": nm, "from": "candidate", "to": "main",
                                "why": "试用期产出 %d 篇" % hits})

    for c in changes:
        log("[pool] %s：%s → %s（%s）" % (c["name"], c["from"], c["to"], c["why"]))
    return changes



def evolve_sources(cfg, store, log=print, days=14):
    """按 `fetch.source_rules` **自动调来源配额 / 停用长期没货的源**。

    旧流程第八节写的是「产出率 ≥20% → 配额×1.5、<5% 且 ≥10 轮 → ÷2、连续 10 轮 0 → 停用」，
    但那是靠人每 50 轮算一次。这里接进每轮末尾。

    ⚠️ **必须带冷却（`cooldown_hours`）**：加成之后产出率会被摊薄，没冷却就会
    「加成 → 摊薄 → 降回 → 又加成」来回震荡，配额永远在两个值之间跳。

    ⚠️ **统计的是「试过但没货」，不是「没试」**：源抓取失败（网络/风控）时一条记录都没有，
    那种情况不会累计 `zero_streak`，所以不会因为断网把好源停掉。

    返回变更列表 `[{name, from, to, why}]`。
    """
    fc = cfg.get("fetch") or {}
    rules = fc.get("source_rules") or {}
    if not rules:
        return []
    boost = float(rules.get("boost_rate") or 0.2)
    halve = float(rules.get("halve_rate") or 0.05)
    boost_runs = int(rules.get("boost_after_runs") or 5)
    halve_runs = int(rules.get("halve_after_runs") or 10)
    retire_zero = int(rules.get("retire_after_zero_runs") or 10)
    cooldown_h = float(rules.get("cooldown_hours") or 24)
    max_q = int(rules.get("max_quota") or 10)
    min_tier = int(((cfg.get("judge") or {}).get("min_tier")) or 2)

    try:
        stats = {x["name"]: x for x in store.source_stats(days=days, min_tier=min_tier)}
    except Exception as e:
        log("[src] 统计来源表现失败：%r" % e)
        return []
    if not stats:
        return []

    now = time.time()
    changes = []
    for sc in (cfg.get("sources") or []):
        nm = str(sc.get("name") or "").strip()
        st = stats.get(nm)
        if not st:
            continue
        q = int(sc.get("quota") or 1)
        tuned = int(sc.get("quota_tuned_at") or 0)
        cooled = (now - tuned) < cooldown_h * 3600 if tuned else False

        # **超标回压**（2026-11-26）：`max_quota` 原来只限制「不再加成」，
        # 所以把配置从 9999 改回 10 之后，已经涨到 4999 的源不会自己降下来
        # —— 那个上限等于没有。这里做成**不受冷却限制**：它纠正的是
        # 「配置改小了但结果没跟着变」，和产出率无关，没理由等 24 小时。
        if q > max_q:
            sc["quota"] = max_q
            sc["quota_tuned_at"] = int(now)
            changes.append({"name": nm, "from": "配额 %d" % q,
                            "to": "配额 %d" % max_q,
                            "why": "超过上限 %d" % max_q})
            continue

        # ②（新增，2026-11-24）**连续抓取失败 → 报警，不淘汰**
        #
        # 为什么和 ① 分开：这两件事的处置正相反。
        #   · 抓到了但都是低分 → 淘汰（这个源对你没价值）
        #   · 压根抓不到（代理挂了/源下线）→ **不能淘汰**，那是环境问题，
        #     淘汰掉等于把「网络故障」记成「这个源不好」，故障恢复后还得手动加回来
        # 之前两者共用 `zero_streak`（只看账本），结果是「抓不到」既不会淘汰也不会告警——
        # 完全没人管。现在用 `source_runs` 的 `fail_streak` 单独判。
        fs = int(st.get("fail_streak") or 0)
        if fs >= 3:
            changes.append({"name": nm, "from": "抓取失败", "to": "连续失败",
                            "why": "连续 %d 轮抓不到（最近失败 %d 次）。"
                                   "这是网络或源本身的问题，**不会自动停用**——"
                                   "先看代理/地址通不通。" % (fs, int(st.get("fails") or 0))})
            continue

        # ① 连续零产出 → 停用（不受冷却限制，这是止损）
        if st["zero_streak"] >= retire_zero:
            if sc.get("enabled", True) and not cooled:
                sc["enabled"] = False
                sc["quota_tuned_at"] = int(now)
                # **停用原因要留在配置里**（2026-11-24 用户问「这个怎么停用了」）。
                # 原来只写进 `changes` 返回值——那是给当轮日志看的，界面读不到，
                # 用户只看到「（停用）」不知道是坏了还是被淘汰了，只能来问。
                # 「零产出」在这套统计里 = **没有 2 档以上的记录**，
                # 可能是「抓到了但都低分」，也可能是「压根没抓到」（抓取失败不进账本）。
                # 两种都说清，别让用户猜。
                sc["auto_disabled_at"] = int(now)
                sc["auto_disabled_reason"] = (
                    "连续 %d 轮没有 2 档以上的内容（共跑过 %d 轮 / 判过 %d 条）。"
                    "可能是这个源的产出大多是速览级，也可能是最近抓取一直失败 —— "
                    "要恢复就在上面把「启用」勾上。"
                    % (st["zero_streak"], st["runs"], st["tries"]))
                changes.append({"name": nm, "from": "启用", "to": "停用",
                                "why": "连续 %d 轮零产出（跑过 %d 轮 / 判过 %d 条）"
                                       % (st["zero_streak"], st["runs"], st["tries"])})
            continue

        if cooled:
            continue
        if st["runs"] < min(boost_runs, halve_runs):
            continue          # 跑得太少，下不了结论

        rate = float(st["rate"])
        newq, why = q, ""
        if rate >= boost and st["runs"] >= boost_runs and q < max_q:
            newq = min(max_q, max(q + 1, int(round(q * 1.5))))
            why = "产出率 %.0f%% ≥ %.0f%%（%d 轮出 %d 篇）" % (
                rate * 100, boost * 100, st["runs"], st["hits"])
        elif rate < halve and st["runs"] >= halve_runs and q > 1:
            newq = max(1, q // 2)
            why = "产出率 %.0f%% < %.0f%%（%d 轮只出 %d 篇）" % (
                rate * 100, halve * 100, st["runs"], st["hits"])

        if newq != q:
            sc["quota"] = newq
            sc["quota_tuned_at"] = int(now)
            changes.append({"name": nm, "from": "配额 %d" % q, "to": "配额 %d" % newq,
                            "why": why})

    for c in changes:
        log("[src] %s：%s → %s（%s）" % (c["name"], c["from"], c["to"], c["why"]))
    return changes



def promote_candidates(cfg, store, log=print, need=3):
    """抄多来源巡检的「新方向」规则：**反复冒出来、但池里没有的方向 → 自动进候选池**。

    「反复」用判档给出的 cluster 数：如果某个簇对不上池里任何一个方向，说明它是
    池子没覆盖的新方向；出现 ≥need 次就作为候选方向进池（试用，不直接进主池）。
    """
    pool = (cfg.get("fetch") or {}).get("direction_pool")
    if pool is None:
        pool = []
        (cfg.setdefault("fetch", {}))["direction_pool"] = pool
    names = [str(d.get("name") or "") for d in pool]
    added = []
    try:
        counts = store.cluster_counts(300)
    except Exception:
        return added
    for cl, n in counts:
        if n < need:
            continue
        if any(cl in nm or nm in cl for nm in names):
            continue
        pool.append({"name": cl, "keywords": [cl], "level": "candidate", "weight": 1})
        names.append(cl)
        added.append(cl)
    return added



def prune_retired_directions(cfg, log=print):
    """把已停用（`retired`）的方向从 `fetch.directions` 里摘掉 —— **停用要真的停抓**，
    只在池子里标个状态、抓取时照跑，等于没停。

    返回被摘掉的方向名列表。
    """
    fc = cfg.get("fetch") or {}
    retired = {str(d.get("name") or "").strip()
               for d in (fc.get("direction_pool") or [])
               if d.get("retired")}
    if not retired:
        return []
    cur = [str(x) for x in (fc.get("directions") or [])]
    keep = [x for x in cur if x not in retired]
    if len(keep) == len(cur):
        return []
    gone = [x for x in cur if x in retired]
    fc["directions"] = keep
    log("[pool] 停用方向已从抓取列表移除：%s" % "、".join(gone))
    return gone
