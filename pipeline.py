# -*- coding: utf-8 -*-
"""主流程：抓 → 入队 → 判档 → 写笔记。

**三个阶段的边界要清楚**：

    fetch   只负责「拿到候选」      —— 不判断好坏
    judge   只负责「打一个档位」    —— 不决定写不写
    write   只负责「按档位落盘」    —— 不再回看内容

任何一步失败都**不炸整条流水线**：某个源挂了就跳过它，
某条判不出来就记 None（下一轮还能再判）。
"""
import io
import json
import os
import re
import time
# 抓取并发**不用** `ThreadPoolExecutor`（它的线程 `daemon=False`，`shutdown(wait=False)`
# 也不让进程退出——2026-11-22 实测），改成自己起 daemon 线程 + 队列。见 `fetch_all`。
import urllib.request

from . import config as C
from .http import Http
from .judge import Judge
from .sources import SourceError, make_source
from .sources.base import Item
from .store import Store
from ._util import (PROGRESS, _prog, _prog_end, _now, _slug, _dlog,
                     _try_write)
from .report import daily_report, maybe_daily_report, _report_head, _report_clusters, _report_sources, _report_top
from .evolve import evolve_pool, evolve_sources, promote_candidates, prune_retired_directions
from .fetch import fetch_all, _fetch_many, _ingest, _build_source_list, _resolve_directions
from .transcribe import _maybe_transcribe
from .download import download_video, _download_direct, _probe_file, _looks_like_file, _ext_of, _bvid, _bvid_of, _safe_name
from .notes import _write_note, _write_evergreen, _note_rel_dir, _note_mode, _note_lines







def _log_usage(cfg, usage, items):
    """把这一轮的真实 token 用量追加到 `tmp/judge-usage.jsonl`（**一行一轮**）。

    失败一律不吵——统计只是给人看个量级，不能因为写日志把判档搞坏。
    只记有 `calls` 的（空跑的一轮没有参考价值）。
    """
    if not usage or not int(usage.get("calls") or 0):
        return
    rec = {
        "ts": int(time.time()),
        "items": int(items or 0),
        "calls": int(usage.get("calls") or 0),
        "prompt": int(usage.get("prompt") or 0),
        "completion": int(usage.get("completion") or 0),
        "model": ((cfg.get("llm") or {}).get("model") or "deepseek-chat"),
    }
    try:
        p = os.path.join(C.PKG_PARENT, "tmp", "judge-usage.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def judge_pending(cfg, store, log=print, limit=None, should_stop=None, run=""):
    """从队列取内容判档 → 记账本 → 按档位写笔记。返回统计。

    `should_stop` 是无参回调，每处理一条前问一次。返回 True 就停：
    **已评的保留、剩下的还留在队列里**——中途取消不该丢结果，
    也不该把没评的算成评过（所以返回值里 judged 是实际处理数，不是取出的条数）。
    """
    lim = int(limit or ((cfg.get("limits") or {}).get("max_items_per_run") or 30))
    rows = store.pending(limit=lim)
    if not rows:
        log("[judge] 队列空，没东西要判")
        return {"judged": 0, "tiers": {}, "notes": 0}

    _prog(stage="judge", total=len(rows), done=0, detail="开始评级")
    j = Judge(C.llm_for(cfg, "judge"))
    if not j.available():
        log("[judge] 没有可用的 API key，判档跳过（队列保留，下次再判）")
        return {"judged": 0, "tiers": {}, "notes": 0, "reason": "no key"}

    from .sources.base import Item
    tiers = {}
    notes = 0
    #: 该写却没写成的篇数（写盘失败 / `_try_write` 两条路都不通）。
    #: 和 `notes` 分开 —— 「判了 30 条、写了 25 篇」这种缺口必须能解释。
    notes_failed = 0
    videos = 0
    asr_done = 0
    asr_budget = None   # 本轮转写预算，第一次用时才建
    min_tier = int(((cfg.get("judge") or {}).get("min_tier")) or 2)
    _outp = cfg.get("output") or {}
    # 永久笔记：**默认关**（要额外调模型，花钱），且只对高档位做
    ev_on = bool(_outp.get("evergreen", False))
    ev_min = int(_outp.get("evergreen_min_tier") or 3)
    evergreens = 0
    done = 0
    stopped = False
    # **判档阶段的总时长上限**（2026-11-24 加，用户报「等待时间太长」）。
    #
    # 只改 `judge.timeout` 不够：那是**单条**的上限（原来配置里是 9999 秒 = 2.7 小时！）。
    # 一轮要判 30 条，遇到 API 连不上时，30 × 60 秒 = 半小时，用户那边就是「跑一轮没反应」。
    # 这里给整段一个硬上限，到点就把剩下的留在队列里（下一轮再判，不丢）。
    _jcfg = cfg.get("judge") or {}
    try:
        j_budget = float(_jcfg.get("total_budget_seconds") or 180)
    except Exception:
        j_budget = 180.0
    j_deadline = time.time() + max(10.0, j_budget)
    for r in rows:
        if should_stop and should_stop():
            stopped = True
            log("[judge] 收到取消：已评 %d 条保留，剩下 %d 条回队列"
                % (done, len(rows) - done))
            break
        # 到点就收工：**剩下的留在队列里**，下一轮接着判（不丢，也不算失败）
        if time.time() >= j_deadline:
            log("[judge] 本轮判档到点时（%ds），已评 %d 条，剩下 %d 条留队列"
                % (int(j_budget), done, len(rows) - done))
            stopped = True
            break
        it = Item(title=r["title"], url=r["url"], summary=r["summary"],
                  source=r["source"], published=r.get("published"),
                  # **extra 要一路带下来**（2026-11-22）：里面是抓取时拿到的热度
                  # （B站 play / V2EX replies / HN points）。不传的话账本 `hot`
                  # 永远是 NULL，排行页就没数据可排。
                  extra=r.get("extra") or {})
        tier, why, cluster = j.judge(it)
        # ⚠️ **立刻取出来存局部变量**（2026-11-26 修的真 bug）：
        # `j.last_title_zh` 是**实例属性**，而下面 `j.distill()` 一开头就会把它清空
        # （`judge.py` 里那句 `self.last_title_zh = ""`）。
        # 后果：142 行写笔记时有值、205 行记账时已经变成空 ——
        # **笔记里是中文标题，账本 `title_zh` 是 ''**，列表显示英文、笔记显示中文，
        # 用户看到的就是「怎么还有英文标题」。
        # 教训：**共享可变状态在一条长流程里会被中间调用踩掉，拿到就存下来。**
        title_zh_now = getattr(j, "last_title_zh", "") or ""
        # ⚠️ **先写笔记再记账**：`record()` 要带上 note_path，
        # 否则「写过多少篇」永远统计不出来（2026-11-22 之前一直是空的）。
        # `_write_note` 内部有 try/except，写盘失败只会返回 ""，不会把这条弄丢。
        # 摘要翻译：**只对 3 档做**（用户 2026-11-23 定）。
        # 摘要 600 字，翻译成本是标题的 10 倍；3 档才值得。
        sum_zh = ""
        if tier and int(tier) >= 3 and (it.summary or "").strip():
            try:
                sum_zh = j.translate(it.summary, max_tokens=900)
            except Exception:
                sum_zh = ""
        np = _write_note(cfg, it, tier, why, cluster,
                         title_zh=title_zh_now,
                         summary_zh=sum_zh)
        if np:
            notes += 1
        elif _note_mode(cfg, tier or 0):
            # **该写却没写成**（2026-11-29 加）。
            # `_write_note` 返回空串有三种原因，之前全混在一起：
            #   ① `notes_root` 没配 → 正常（`_note_mode` 会返回空，不进这个分支）
            #   ② 这一档配的是 skip → 正常（同上，`_note_mode` 返回空）
            #   ③ **写盘失败 / 降级也没有** → 真失败 ← 只有这个会进来
            # 原来写完 `if np: notes += 1` 就没了，**写失败完全静默** ——
            # 用户只会看到「判了 30 条、写了 25 篇」，那 5 条去哪了没人知道。
            notes_failed += 1
        # 永久笔记：只对够格的内容提炼「一条可复用的想法」。
        # ⚠️ 这一步**要额外调一次模型**，所以默认关、且只对高档位做——
        # 全开的话每轮成本翻倍，而大部分内容本来就不值得留成想法。
        if ev_on and tier and int(tier) >= ev_min:
            d = j.distill(it, tier, why, cluster)
            if d.get("ok"):
                if _write_evergreen(cfg, it, tier, why, cluster, d):
                    evergreens += 1
                    log("[evergreen] + %s" % d.get("title", "")[:30])
            else:
                log("[evergreen] 跳过：%s" % str(d.get("why") or "")[:60])
        # ⚠️ **下载/转写要放在 record 之前**（2026-11-22 改）：
        # 账本现在要记「这条最终去了哪」（file_path / asr_chars），
        # 而那两个值只有干完活才有。原来先 record 再下载，路径永远存不进去。
        file_path = ""
        try:
            file_path = download_video(cfg, it, cluster, tier, min_tier=min_tier, log=log) or ""
        except Exception as e:
            log("[download] 出错：%s" % str(e)[:80])
        if file_path:
            videos += 1

        # 转写（2026-11-22 扩到所有来源）：
        # 原来只在 B站 无字幕时兜底。现在凡是「本地有音视频」的都按门槛转——
        # **只有够格的才转**（medium 是 1.3 倍实时，全转会把一轮拖到几十分钟）。
        asr_chars, asr_path, asr_err = None, "", ""
        try:
            if asr_budget is None:
                # 预算只在**第一轮真正用到时**建：`max_per_run` 是「本轮最多转几条」
                _a = cfg.get("asr") or {}
                asr_budget = {"left": max(0, int(_a.get("max_per_run") or 3))}
            # **转写要单独报进度**（2026-11-24）：它是整条链路里最慢的一步
            # （faster-whisper 1.3 倍实时，3 分钟音频要 4 分钟）。
            # 不报的话，进度条会停在「评级 5/30」好几分钟，看起来像卡死。
            # ⚠️ **而且转写发生在循环中间**，`j_deadline` 要等它跑完才检查一次 ——
            # 它能把整个判档预算直接顶穿（实测 244 秒里有一大半是它）。
            # 所以：**剩余时间不够就不转**，留给下一轮。用户要的是「别太久」，
            # 少转一条不影响正确性（队列里的内容和账本都还在）。
            _asr_need = 30 + int(((cfg.get("asr") or {}).get("max_seconds") or 90)) * 1.4
            _left_j = j_deadline - time.time()
            if (asr_budget.get("left", 0) > 0 and tier and int(tier) >= min_tier
                    and _left_j >= _asr_need):
                _prog(detail="转写中：%s" % (it.title or "")[:26])
                asr_chars, asr_path, asr_err = _maybe_transcribe(
                    cfg, it, cluster, tier,
                    file_path=file_path,
                    min_tier=min_tier, log=log,
                    budget=asr_budget)
                _prog(detail=(it.title or "")[:40])
                if asr_chars:
                    asr_done += 1
            elif asr_budget.get("left", 0) > 0 and tier and int(tier) >= min_tier:
                log("[asr] 剩余时间不够（%.0f 秒 < 需要的 %.0f 秒），这条先不转"
                    % (max(0, _left_j), _asr_need))
        except Exception as e:
            log("[asr] 出错：%s" % str(e)[:80])
            asr_err = "调用转写时异常：%s" % str(e)[:80]

        store.record(it, tier, why, note_path=np or "", cluster=cluster, run=run,
                     file_path=file_path, asr_chars=asr_chars, asr_path=asr_path,
                     # 失败原因跟着入库（2026-11-24）：只记 asr_chars=0 的话，
                     # 界面只能说「转过但没出字」，分不清没人声还是取不到音频。
                     asr_error=asr_err,
                     # 判档那一次调用顺带让模型给了中文译名（2026-11-23），这里直接落库，
                     # **不再单独调一次翻译**——那要多花一倍的钱，而且慢。
                     title_zh=title_zh_now)
        store.dequeue(r["key"])
        if tier:
            tiers[tier] = tiers.get(tier, 0) + 1
        log("[judge] %s %-14s tier=%s %-8s %s" % (
            "✓" if tier else "?", r["source"][:14], tier or "-",
            (cluster or "-")[:8], (why or "")[:36]))
        done += 1
        _prog(done=done, detail=(it.title or "")[:40])
    _log_usage(cfg, j.usage, done)
    # **「该写没写成」要说出来**（2026-11-29）：不然用户只看到
    # 「判了 30 条、写了 25 篇」，那 5 条悄无声息地没了。
    if notes_failed:
        log("[notes] ⚠ 有 %d 篇该写却没写成 —— 检查 output.notes_root 是否存在/可写"
            % notes_failed)
    return {"judged": done, "tiers": tiers, "notes": notes,
            "notes_failed": notes_failed,
            "videos": videos,
            "asr": asr_done, "evergreens": evergreens,
            "cancelled": stopped, "total": len(rows), "usage": j.usage}








def run_once(cfg=None, log=print, fetch=True, judge=True):
    cfg = cfg or C.load()
    outp = cfg.get("output") or {}
    db_path = outp.get("db") or os.path.join(
        os.path.dirname(outp.get("ledger") or "tmp/x"), "patrol.db")
    store = Store(db_path)
    # 本轮 id：账本靠它把「同一轮抓的几条」归到一起，没有它就算不出「连续 N 轮」
    run_id = time.strftime("%Y%m%d-%H%M%S")
    try:
        stat = {"t0": _now(), "db": db_path, "run": run_id,
                "queue_before": store.queue_size()}
        if fetch:
            added, results = fetch_all(cfg, store, log=log)
            stat["fetched"] = added
            stat["sources"] = results
        if judge:
            stat.update(judge_pending(cfg, store, log=log, run=run_id))
            # 自动加候选池：反复出现、池里没有的方向（抄多来源巡检的【新方向】规则）
            try:
                added = promote_candidates(cfg, store, log=log)
                if added:
                    C.save(cfg)
                    log("[pool] 自动进候选池：%s" % "、".join(added))
                    stat["promoted"] = added
            except Exception as e:
                log("[pool] 自动加候选池失败：%r" % e)
            # 自动升降级：该降的降、该退的退、该转正的转正（pool_rules 的三个阈值）
            try:
                ev = evolve_pool(cfg, store, log=log)
                pruned = prune_retired_directions(cfg, log=log) if ev else []
                if ev or pruned:
                    C.save(cfg)
                    stat["evolved"] = ev
                    if pruned:
                        stat["pruned_dirs"] = pruned
            except Exception as e:
                log("[pool] 自动升降级失败：%r" % e)
            # 来源配额：产出率决定多抓还是少抓（旧流程第八节的另一半）
            try:
                src_ch = evolve_sources(cfg, store, log=log)
                if src_ch:
                    C.save(cfg)
                    stat["sources_evolved"] = src_ch
            except Exception as e:
                log("[src] 自动调配额失败：%r" % e)
            # 日报：过了设定钟点、昨天还没写过，就写一份（幂等，每轮调没事）
            try:
                rp = maybe_daily_report(cfg, store, log=log)
                if rp:
                    stat["report"] = rp
            except Exception as e:
                log("[report] 日报失败：%r" % e)
        stat["queue_after"] = store.queue_size()
        stat["t1"] = _now()
        return stat
    finally:
        _prog_end()      # 不管成功失败，进度都要清掉，否则界面永远停在那
        store.close()
