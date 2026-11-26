"""fetch —— 从 pipeline.py 拆出"""

import io
import json
import os
import queue
import re
import threading
import time
import urllib.request

from . import config as C
from ._util import _dlog, _now, _prog, _slug, _try_write
from .http import Http
from .sources import SourceError, make_source
from .store import Store

#: 代理不通的提示只报一次（每个源会各建一个 Http 实例）
_PROXY_WARNED = []



def fetch_all(cfg, store, log=print, only=None, adhoc=None):
    """抓所有启用源 → 入队。返回 `(新增数, 各源结果)`。

    **只做编排**：准备源 → 并发抓 → 入队 → 收尾。每一步的细节都在上面三个函数里。

    `adhoc`：临时源规格列表（不写进配置、只这一轮用），见 `_append_adhoc`。
    """
    mq = int(((cfg.get("limits") or {}).get("max_queue")) or 0)
    sources = _build_source_list(cfg, log, last_run=_pool_last_run(store))
    if adhoc:
        sources = _append_adhoc(sources, cfg, adhoc, log)
    if not sources:
        log("[fetch] 没有配置任何数据源（tools/patrol.config.json 的 sources 是空的）")
        return 0, []

    todo = [sc for sc in sources
            if not only or (sc.get("name") or sc.get("type") or "?") in only]
    if not todo:
        return 0, []

    # 连续失败 / 没到抓取间隔的源先跳过（2026-11-26）：`only` 非空 = 用户手动点名要抓，
    # **这时候不拦** —— 他点「抓」就是想试，被挡回去会更困惑。
    skips = []
    if not only:
        todo, skips = _cool_down(todo, store, cfg, log)
        if not todo:
            log("[fetch] 所有源都在冷却期 / 没到抓取间隔，这一轮不抓")
            return 0, [{"source": n, "ok": False, "cooled": True, "reason": r}
                       for n, r in skips]

    rows, budget = _fetch_many(todo, cfg, log)
    # run id 和 `pipeline.run_once` 里的一致（同一秒生成的会相同，无妨）
    _run = time.strftime("%Y%m%d-%H%M%S")
    added, results = _ingest(store, rows, mq, log, run=_run)

    # 跳过的源进 results（让界面能显示「这个源在冷却中 / 还没到间隔」），
    # 但**不进 source_runs** —— 它这一轮根本没抓，记一条失败会让 fail_streak
    # 继续涨、永远出不了冷却期。
    for _n, _r in skips:
        results.append({"source": _n, "ok": False, "cooled": True, "reason": _r})

    # 预算用完 / 有源没回来：把缺口记成「本轮跳过」，**不静默**
    done = {r["source"] for r in results}
    missed = [sc for sc in todo if (sc.get("name") or sc.get("type") or "?") not in done]
    for sc in missed:
        results.append({"source": sc.get("name") or sc.get("type") or "?",
                        "ok": False,
                        "reason": "超过整轮预算 %d 秒，本轮跳过" % int(budget)})
    if missed:
        log("[fetch] 整轮预算 %d 秒用完，%d 个源没回来（已抓到的照常入队）"
            % (int(budget), len(missed)))

    # 并发完成的顺序是随机的，按名字排一下，界面上看着稳定
    results.sort(key=lambda r: str(r.get("source") or ""))

    # 全军覆没时把话说清楚（2026-11-22 实测踩到）：
    # 这台机器**访问外网需要代理**，而 `fetch.proxy` 默认是空（直连）——
    # 于是几个源的 DNS 卡住、占满并发位，整轮一条都抓不到，**但程序不报错**。
    # 只在「成功 0 个」时提示：失败一两个是正常的源失效，不该每次都弹。
    if results and not any(r.get("ok") for r in results):
        # ⚠️ 冷却中的源不算「真失败」（它这一轮压根没抓）——否则会误报
        # 「全都失败了，是不是代理没开」。
        _real = [r for r in results if not r.get("cooled")]
        if not _real:
            return added, results          # 全在冷却，没什么可报的
        pc = ((cfg.get("fetch") or {}).get("proxy") or "").strip()
        if not pc:
            log("[fetch] ⚠️ 这一轮 %d 个源全部失败。`fetch.proxy` 现在是空的（直连）——"
                "如果这台机器访问外网要走代理，填上它再试"
                "（设置 → 抓取方向 → 代理，例如 http://127.0.0.1:10808）。" % len(_real))
        else:
            log("[fetch] ⚠️ 这一轮 %d 个源全部失败。代理已配 %s，先确认它还在跑。"
                % (len(_real), pc))
    return added, results



def _fetch_many(todo, cfg, log=print):
    """并发抓一批源，返回 [(名字, 源配置, items 或 None, 错误或 None)]。

    **三个设计决定，都是踩出来的**：
    1. 每个线程自己的 `Http`——它持有一个 `_opener`，共享等于赌它线程安全，不赌。
    2. **不用 `ThreadPoolExecutor`**：它的线程 `daemon=False`，超时后 `shutdown(wait=False)`
       照样让进程退不出去（2026-11-22 实测）。
    3. **必须有总预算**：`urlopen` 的 timeout 只覆盖 socket、**不覆盖 DNS**，
       一个卡在 DNS 上的源能让整轮无限等下去。
    """
    fc = cfg.get("fetch") or {}
    # **整轮抓取的总预算**（2026-11-24 从 180 秒调到 45 秒）。
    #
    # 为什么之前那么慢：`retries=2` + `timeout=25` 意味着**一个挂掉的源最多等 75 秒**
    # （3 次尝试 × 25 秒），而 8 个并发位跑 20 个源，只要有几个源连不上，
    # 最后 5 个能拖到 3 分钟。用户原话「不用关（重试），但是等待时间太长了」。
    #
    # 所以：**重试保留**（网络抖动时它有用），**但整轮有个硬上限**。
    # 到点就收工，没回来的源记「超时」——下一轮还会再抓，不是丢数据。
    #
    # 45 秒的依据：实测正常情况 20 个源 25 秒左右能回来 16 个（8 并发）。
    # 留 20 秒余量给慢源。要更宽松可在配置里加 `fetch.total_budget_seconds`。
    budget = float(fc.get("total_budget_seconds") or 45)
    deadline = time.time() + max(5.0, budget)

    def _one(sc):
        nm = sc.get("name") or sc.get("type") or "?"
        h = Http(timeout=fc.get("timeout") or 25,
                 user_agent=fc.get("user_agent"),
                 retries=int(fc.get("retries") or 2),
                 proxy=fc.get("proxy"))
        # 代理连不上时 `Http` 会自动退回直连，并在 `proxy_note` 里写一句。
        # **只报一次**（20 个源会各建一个 Http，否则日志刷 20 行同样的）。
        _note = getattr(h, "proxy_note", "")
        if _note and not _PROXY_WARNED:
            _PROXY_WARNED.append(_note)
            log("[fetch] " + _note)
        src = make_source(sc, http=h, global_cfg=cfg)
        if src is None:
            return nm, sc, None, "unknown type"
        try:
            r = src.fetch()
            # 「降级过」要说出来（2026-11-26）：B站 UP 主源的空间接口被风控时
            # 会自动改用搜索接口，**结果变少但不报错**——不说的话用户会以为
            # 「这个 UP 只发了这么几条」。
            _dn = getattr(src, "downgrade_note", "")
            if _dn:
                log("[fetch] %-16s ⚠ %s" % (nm, _dn))
            return nm, sc, r, None
        except SourceError as e:
            return nm, sc, None, e.reason
        except Exception as e:
            return nm, sc, None, repr(e)

    import queue as _q
    import threading
    out_q = _q.Queue()
    # 并发数（2026-11-26 改成可配置 + 默认 12）：
    # 原来是硬编码 8 —— 20 个源要分 3 批，每批最坏 15×2=30 秒，3 批就 90 秒，
    # 而整轮预算只有 60 秒 → **总有 8 个源排不上队**，报「超时未返回」。
    # 12 个位 = 2 批，刚好装得下。
    # 为什么不设更大：源是 20 个不同域名，12 并发不会有站被同时打太多次；
    # 再高收益递减（瓶颈会变成 DNS / 代理）。
    try:
        _conc = int((cfg.get("fetch") or {}).get("concurrency") or 12)
    except Exception:
        _conc = 12
    sem = threading.Semaphore(max(1, min(_conc, len(todo))))

    # ⚠️ **进度必须在这里设，不能放到收结果循环那里**（2026-11-23 踩）：
    # 下面这个 for 里 `sem.acquire()` 会排队（8 个并发位抓 21 个源），
    # 等所有线程起完时，前 8 个源早抓完了 —— 那 20 多秒界面一片空白。
    _prog(stage="fetch", total=len(todo), done=0, detail="并发抓取中")

    def _runner(sc):
        try:
            r = _one(sc)
        except Exception as e:      # 兜底：别让线程死得无声
            r = (sc.get("name") or "?", sc, None, repr(e))
        finally:
            sem.release()
        out_q.put(r)

    for sc in todo:
        # ⚠️ **`sem.acquire()` 必须带超时**（2026-11-24 修，用户报「等待时间太长」）。
        #
        # 原来是无参 `sem.acquire()` —— 只要有一个线程卡死（DNS 挂住、socket 半开），
        # 它永远不 `release()`，这个循环就**永远等在这里**，
        # 而下面收结果循环的 `deadline` 压根没机会执行。
        # 表现就是：明明设了 45 秒预算，却跑了好几分钟。
        left = deadline - time.time()
        if left <= 0:
            break
        if not sem.acquire(timeout=min(left, 5.0)):
            # 抢不到并发位又到点了 —— 剩下的源算没跑，下面会补「超时未返回」
            break
        threading.Thread(target=_runner, args=(sc,), daemon=True).start()

    got = []
    while len(got) < len(todo):
        left = deadline - time.time()
        if left <= 0:
            break
        try:
            r = out_q.get(timeout=min(left, 5.0))
        except _q.Empty:
            continue
        got.append(r)
        # 每回来一个源就更新：界面要能看到「抓取 7/21」
        _prog(done=len(got), detail=str(r[0] or ""))

    # **到点没回来的源必须记账**（2026-11-24）：直接 break 会让它们静默消失，
    # 日志里看不出「这轮少抓了几个源、为什么少」。用户会以为「这个源没内容」。
    if len(got) < len(todo):
        seen = {g[0] for g in got}
        for sc in todo:
            nm = sc.get("name") or sc.get("type") or "?"
            if nm not in seen:
                got.append((nm, sc, None,
                            "超时未返回（整轮 %d 秒预算用完）" % int(budget)))
    return got, budget



def _fmt_minutes(m):
    """把分钟数说成人话：1440 分钟没人想心算（2026-11-26）。

    ⚠️ 用 `%.1f` 而不是 `%.0f`：90 分钟会显示成「2 小时」（四舍五入）——
    而「1.5 小时」才准确。整点时才去掉小数。
    """
    try:
        m = float(m)
    except Exception:
        return "%s 分钟" % m
    if m >= 1440:
        v = m / 1440.0
        return ("%.0f 天" % v) if abs(v - round(v)) < 0.05 else ("%.1f 天" % v)
    if m >= 60:
        v = m / 60.0
        return ("%.0f 小时" % v) if abs(v - round(v)) < 0.05 else ("%.1f 小时" % v)
    return "%g 分钟" % m


def _cool_down(todo, store, cfg, log=print):
    """这一轮该跳过哪些源。返回 `(要抓的, [(名字, 原因)])`。

    两种跳过原因：

    **① 冷却**（2026-11-26）：`B站·大肥鱼尾巴软乎乎` 的 quota 是 4999，
    auto 每 16 分钟打一次 `/x/space/wbi/arc/search`，B站 连续回
    `code=-352 风控校验失败` / `HTTP 412`——**越撞越严，24 次一次没成**。
    V2EX 同理（49 次，被墙）。

    **② 源级最小间隔**（2026-11-26）：给单个源配 `min_interval_minutes`，
    它两次抓取之间至少隔这么久。**这是给「不适合高频」的源用的** ——
    B站空间接口就是典型，光靠冷却只是「失败后停一会」，
    而它根本不该每 16 分钟被撞一次。

    **为什么不是「停用」**：停用等于把「网络/风控问题」记成「这个源不好」，
    恢复后还得手动加回来（这个教训 2026-11-24 已经吃过）。

    **为什么跳过的源不写 `source_runs`**：它这一轮**根本没抓**，记一条失败会让
    `fail_streak` 继续涨 —— 那就永远出不了冷却期。所以它只进 `results`（给界面看），
    不进尝试记录。
    """
    fs = cfg.get("fetch") or {}

    # ⚠️ **不能写 `x or 默认值`**（2026-11-26 自己的测试抓出来的）：
    # `int(fs.get("cooldown_after_fails") or 6)` 在用户把值设成 **0** 时会变成 6 ——
    # 因为 `0 or 6` 等于 6，于是「设 0 关掉冷却」静默失效，而 `thr <= 0` 那条判断
    # 永远不成立。要区分「没配」（None / 空串）和「配了 0」。
    def _cfg_num(key, dflt, cast):
        v = fs.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            return dflt
        try:
            return cast(v)
        except Exception:
            return dflt

    thr = int(_cfg_num("cooldown_after_fails", 6, float))
    hours = float(_cfg_num("cooldown_hours", 6, float))
    if thr <= 0 or hours <= 0:
        thr, hours = 0, 0.0      # 关掉冷却，但**最小间隔仍然生效**
    try:
        stats = store.source_run_stats(days=3)
    except Exception:
        return todo, []          # 统计拿不到就照常抓，别因为冷却逻辑本身把抓取停了
    now = time.time()
    keep, skips = [], []
    for sc in todo:
        name = sc.get("name") or sc.get("type") or "?"
        st = stats.get(name) or {}

        # ① 冷却
        streak = int(st.get("fail_streak") or 0)
        last_fail = int(st.get("last_fail_ts") or 0)
        if thr > 0 and streak >= thr and last_fail and (now - last_fail) < hours * 3600:
            skips.append((name, "连续失败 %d 次，冷却中（%.0f 小时内先不试）" % (streak, hours)))
            continue

        # ② 源级最小间隔：`min_interval_minutes` 写在**源自己的配置**里
        try:
            mi = float(sc.get("min_interval_minutes") or 0)
        except Exception:
            mi = 0.0
        if mi > 0:
            last_ts = int(st.get("last_ts") or 0)
            if last_ts and (now - last_ts) < mi * 60:
                wait = int((mi * 60 - (now - last_ts)) / 60)
                skips.append((name, "这个源每 %s 才抓一次，还要等 %s"
                                    % (_fmt_minutes(mi), _fmt_minutes(max(1, wait)))))
                continue
        keep.append(sc)

    if skips:
        log("[fetch] %d 个源本轮跳过：%s"
            % (len(skips), "、".join("%s（%s）" % (n, r) for n, r in skips[:4])))
    return keep, skips


def _ingest(store, rows, mq, log=print, run=""):
    """把抓到的商品入队，返回 (新增数, 各源结果)。**入队只在主线程做**（SQLite 不能跨线程）。

    `run` 只用于给 `source_runs` 打轮次标记（2026-11-24 加）——
    有了它才能算「这个源连续几轮没抓到」，而不是「连续几条记录没到 2 档」。
    """
    added = 0
    results = []
    for name, sc, items, err in rows:
        if err is not None:
            # **单个源失败不炸全流程**——但要报出来，不能静默
            log("[fetch] %-16s 失败：%s" % (name, str(err)[:80]))
            results.append({"source": name, "ok": False, "reason": str(err)[:120]})
            # 失败也要留痕：账本记不了「没抓到」，不记的话这个源永远不会被淘汰
            # 也不会被报警 —— 两种处置都是一个死角。
            store.record_source_run(run, name, ok=False, got=0, new=0,
                                    reason=str(err)[:120])
            continue
        quota = int(sc.get("quota") or 1)
        n_new = 0
        for it in items:
            if n_new >= quota * 4:       # 多收一些，判档那一步再筛
                break
            if store.push(it, max_queue=mq):
                n_new += 1
        added += n_new
        log("[fetch] %-16s 抓到 %3d 条，新增 %2d 条" % (name, len(items), n_new))
        results.append({"source": name, "ok": True, "got": len(items), "new": n_new})
        store.record_source_run(run, name, ok=True, got=len(items), new=n_new)
    return added, results



def _build_source_list(cfg, log=print, last_run=None):
    """把配置里的源整理成「这一轮真要抓的列表」：去掉没填地址的，再按方向加搜索源。"""
    sources = [s for s in (cfg.get("sources") or []) if s.get("enabled", True)]
    # 刚加进来还没填的源（界面上的「空白 / 自己填」）不跑：
    # 它不是「抓失败了」，是「还没配好」——当成失败会把日志打满，也会误导判档。
    blank = [s for s in sources
             if not s.get("url") and not s.get("keyword") and not s.get("mid")]
    if blank:
        _bids = {id(s) for s in blank}
        sources = [s for s in sources if id(s) not in _bids]
        log("[fetch] %d 条源还没填地址/关键词，跳过：%s" % (
            len(blank), "、".join((s.get("name") or "?") for s in blank)))

    # 抓取方向：每个关键词再开一路搜索，用配置里**已有的 bili 搜索源**当模板。
    # 这样「加方向」不用改 bili.py，也不用用户另配一个源。
    dirs = _resolve_directions(cfg, last_run)   # [(方向名, 搜索词)]：手选 + 池子补充（轮转）
    if not dirs or not sources:
        return sources
    tpl = next((s for s in sources
                if s.get("type") == "bili"
                and (s.get("mode") or "search") == "search"), None)
    if not tpl:
        log("[fetch] 配了抓取方向，但没有可用的 bili 搜索源当模板，方向被忽略")
        return sources
    for nm, kw in dirs:
        s = dict(tpl)
        # ⚠️ 名字要带前缀：配置里可能已经有同名的 B站 源（「B站·缺氧」），
        # 撞名会让 only 过滤同时命中两个，结果也分不清是谁抓的。
        # **名字用方向名（账本按它统计）、关键词用搜索词**——两者不一定相同：
        # 池里的「心理」是方向名，搜索词是「彭凯平」。
        s["name"] = "方向·" + str(nm)[:10]
        s["keyword"] = str(kw)
        sources.append(s)
    return sources


def _append_adhoc(sources, cfg, specs, log=print):
    """**临时源**：不写进配置，只这一轮用 —— 用来「抓一个没配置过的 UP 主 / 关键词」。

    `specs` 形如：
        [{"name": "抓·某UP", "up": 276526075}]
        [{"name": "抓·某词", "keyword": "deepseek harness"}]

    可选字段：`quota`（默认 9999，即不设上限）、`days`（默认 0 = 不限时间）、
    `with_subtitle`（默认 False —— 取字幕要每篇两次请求，容易撞 B站 限流）。

    模板取自配置里已有的 bili **搜索**源，所以不需要先改配置。
    ⚠️ 2026-11-25 加：这是照 `_build_source_list` 里「方向·<关键词>」那套模式写的，
    区别是那个按方向池成批生成、这个按一次临时请求生成。
    """
    if not specs:
        return sources
    tpl = next((s for s in (cfg.get("sources") or [])
                if s.get("type") == "bili"
                and (s.get("mode") or "search") == "search"), None)
    if not tpl:
        log("[fetch] 没有可用的 bili 搜索源当模板，临时抓取被跳过")
        return sources
    out = list(sources)
    for sp in specs:
        try:
            s = dict(tpl)
            s["name"] = str(sp.get("name") or "临时抓取")[:20]
            s["quota"] = int(sp.get("quota") or 9999)
            d = sp.get("days")
            s["days"] = 0 if d is None else max(0, int(d))
            s["with_subtitle"] = bool(sp.get("with_subtitle", False))
            if sp.get("up"):
                s["mode"] = "up"
                s["mid"] = int(sp["up"])
                s.pop("keyword", None)
            elif sp.get("keyword"):
                s["mode"] = "search"
                s["keyword"] = str(sp["keyword"])
            else:
                log("[fetch] 临时源既没 up 也没 keyword，跳过")
                continue
            out.append(s)
        except Exception as e:
            log("[fetch] 临时源规格不对，跳过：%s（%s）" % (sp, e))
    return out











#: 什么算「可以直接存下来的原文件」。网页 / JSON / XML 不算——存下来也没用。
def _pool_last_run(store):
    """每个方向「上次跑是什么时候」→ `{方向名: ts}`（没跑过 = 0）。

    2026-11-26 加：`_resolve_directions` 要靠它做轮转排序。

    ⚠️ **必须查 `source_runs`（尝试记录），不能查 `ledger`（账本）** ——
    第一版查的是账本，而账本只记**判过档的**内容。于是：
      · 抓到了但还没判档（在队列里）→ 账本没记录 → 这个方向算「没跑过」
      · 下一轮又选它 → **同样的方向被反复抓，队列越堆越多，其他方向永远轮不到**
    实测就是这样：5 个方向连着两轮都被选中。

    `source_runs` 记的是「这一轮抓取试过什么」，成功失败都记 —— 那才是「跑过没有」。
    """
    try:
        rows = store._db.execute(
            "SELECT source, MAX(ts) FROM source_runs WHERE source LIKE '方向·%' "
            "GROUP BY source").fetchall()
    except Exception:
        return {}
    return {str(s).replace("方向·", "", 1): int(t or 0) for s, t in rows}


def _resolve_directions(cfg, last_run=None):
    """本轮要抓的方向 → `[(方向名, 搜索词), ...]`。

    两个来源叠加：
    1. `fetch.directions` —— **用户手选的，永远跑**（名字就是搜索词）
    2. `fetch.direction_pool` 里 `level=main` 且没停用的 —— 按 `weight` 降序补，
       最多补 `auto_dirs_max` 个（`auto_dirs_pool` 关掉就退回老行为）

    ⚠️ **排序还看「上次跑过没有」**（2026-11-26 修）：原来只按 `weight` 降序，
    而 Python 排序是稳定的 —— **weight 相同的保持原顺序**，于是每轮取到的永远是
    同样的前 N 个。实测 14 天里 13 个 main 方向只有 5 个跑过，
    后面 8 个（命理易学/写作/语言传播/健身武术/地理科普/基层治理/哲学思想/AI 实操）
    **一次都没轮到**。池子的意义是「多方向覆盖」，不是「固定前几个」。

    现在排序键是 `(上次跑的 ts, -weight)` —— 从没跑过的 ts=0 排最前，
    跑过的按时间升序（最久的在前），同时间再按 weight。**自然轮转**。

    **用池条目的 `keywords` 当搜索词、用 `name` 当账本上的方向名**：
    名字是「心理」「技术工具」这种大类，直接丢进搜索会搜出一堆杂的；
    而账本要按名字统计——`store.direction_stats()` 认的就是 `方向·<name>`。

    观察池（`observe`）和已停用（`retired`）**不参与自动抓取**——
    「降级」如果只是换个标签、抓取照旧，那这一套升降级就没有意义。
    用户手选的方向不受此限（手动永远优先）。
    """
    fc = cfg.get("fetch") or {}
    last_run = last_run or {}
    out, seen = [], set()
    for x in (fc.get("directions") or []):
        v = str(x).strip()
        if v and v not in seen:
            seen.add(v)
            out.append((v, v))

    if not fc.get("auto_dirs_pool", True):
        return out
    limit = int(fc.get("auto_dirs_max") or 0)
    if limit <= 0:
        return out
    kper = max(1, int(fc.get("auto_dirs_keywords_per") or 1))

    pool = [d for d in (fc.get("direction_pool") or []) if isinstance(d, dict)]
    pool.sort(key=lambda d: (
        int(last_run.get(str(d.get("name") or "").strip(), 0) or 0),
        -int(d.get("weight") or 1),
    ))

    added = 0
    for d in pool:
        if added >= limit:
            break
        if d.get("retired"):
            continue
        if str(d.get("level") or "main") == "observe":
            continue
        nm = str(d.get("name") or "").strip()
        if not nm or nm in seen:
            continue
        kws = [str(k).strip() for k in (d.get("keywords") or []) if str(k).strip()]
        if not kws:
            kws = [nm]
        seen.add(nm)
        for kw in kws[:kper]:
            out.append((nm, kw))
        added += 1
    return out
