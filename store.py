# -*- coding: utf-8 -*-
"""去重 + 队列（SQLite）。

**为什么换掉 seen.md**：它现在 387KB，每轮全量扫一遍、再全量写回。
两个系统（鱼塘/巡检）各写一份还会互相覆盖。SQLite 按主键查是 O(1)，而且能共存。

三张表：

    seen    —— 见过的（去重，永久）
    queue   —— 抓到但没判档的
    ledger  —— 判过档的（含理由，供复盘）
"""
import json
import os
import sqlite3
import time


#: 已经报过的数据库错误位置（同一个位置只报一次，避免每轮刷屏）
_DB_ERR_SEEN = set()


def _db_error(e, where):
    """数据库写操作失败时留痕（2026-11-26 加）。

    **为什么这 5 处不能静默**：它们吞掉的是 `execute` / `commit` 的失败 ——
    也就是「**数据没写进去，但调用方以为写了**」，而且**不会崩溃**。
    典型后果：

      · `record()` 失败 → 笔记文件在、账本里没有 → 列表里找不到它
      · `mark_seen()` 失败 → 下一轮把同一条再抓一遍
      · `_cap_queue` 失败 → 队列无限增长

    **崩溃至少能知道，静默地丢数据不能。** 同一个位置只报一次，
    但第一次必须报出来（stderr，服务日志会收）。
    """
    if where in _DB_ERR_SEEN:
        return
    _DB_ERR_SEEN.add(where)
    try:
        import sys as _sys
        print("[store] 数据库操作失败（%s）：%r" % (where, e), file=_sys.stderr)
    except Exception:
        pass

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    key        TEXT PRIMARY KEY,
    ts         INTEGER NOT NULL,
    source     TEXT,
    title      TEXT,
    tier       INTEGER
);
CREATE TABLE IF NOT EXISTS queue (
    key        TEXT PRIMARY KEY,
    ts         INTEGER NOT NULL,
    source     TEXT,
    title      TEXT,
    url        TEXT,
    summary    TEXT,
    published  TEXT,
    extra      TEXT
);
CREATE TABLE IF NOT EXISTS ledger (
    key        TEXT PRIMARY KEY,
    ts         INTEGER NOT NULL,
    source     TEXT,
    title      TEXT,
    url        TEXT,
    tier       INTEGER,
    why        TEXT,
    note_path  TEXT,
    cluster    TEXT,
    summary    TEXT,
    hot        INTEGER,
    file_path  TEXT,
    asr_chars  INTEGER,
    asr_path   TEXT,
    asr_error  TEXT,
    title_zh   TEXT,
    read       INTEGER DEFAULT 0,
    star       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ledger_ts ON ledger(ts);
CREATE INDEX IF NOT EXISTS idx_ledger_tier ON ledger(tier);

-- 每轮每个源的**抓取结果**（2026-11-24 加）。
--
-- 为什么需要它：`ledger` 只存**判过档的**内容，所以「压根没抓到」这件事
-- 在账本里**一条痕迹都没有**。后果有两个方向：
--   · `source_stats.runs` 少算（看起来只跑了 3 轮，实际跑了 50 轮）
--   · **长期抓不到的源永远不会被淘汰**——它不进 ledger，zero_streak 就不涨
-- 这张表让「失败」也有据可查，和「抓到但都是低分」区分开。
CREATE TABLE IF NOT EXISTS source_runs (
    ts     INTEGER,
    run    TEXT,
    source TEXT,
    ok     INTEGER,      -- 1=抓取成功 / 0=失败
    got    INTEGER,      -- 这个源这次抓到几条
    new    INTEGER,      -- 其中新入队几条
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_sr_ts ON source_runs(ts);
CREATE INDEX IF NOT EXISTS idx_sr_source ON source_runs(source);
-- 「同一源同一标题」的去重查询要它（2026-11-25 加）：
-- `_seen_recent_title` 每次入队都查一次，没有索引就是全表扫。
CREATE INDEX IF NOT EXISTS idx_seen_src_title ON seen(source, title, ts);
"""


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, timeout=10)
        self._db.executescript(SCHEMA)
        self._migrate()
        self._db.commit()

    def _migrate(self):
        """老库补列。**CREATE TABLE IF NOT EXISTS 不会给已有表加字段**，
        所以新增字段必须在这里显式 ALTER 一次，否则老用户升级后写入就报错。

        `run`（2026-11-22 加）：每轮抓取一个 id。**没有它就算不出「连续 N 轮零产出」**——
        一轮可能抓回 5 条，按「连续 5 条记录」数会和「5 轮」差一个数量级。

        `summary`（2026-11-22 加）：判档时把摘要一起存进来。
        **没有它，账本就只能按标题搜**——「查资料」时搜不到内容，等于只是个链接列表。
        """
        try:
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(ledger)")}
            if "cluster" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN cluster TEXT")
            if "run" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN run TEXT")
            if "summary" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN summary TEXT")
            # 热度（2026-11-22 加）：B站 的 play、V2EX 的 replies、HN 的 points…
            # 没有热度的源（纯 RSS）存 NULL —— **NULL 和 0 要分开**，
            # 「这个源没有热度数据」和「热度确实是 0」是两件事。
            if "hot" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN hot INTEGER")
            # 「这条最终去了哪」三列（2026-11-22 用户要求详情弹窗能看见）：
            # **asr_chars 用 NULL 区分「没转」和「转了但空」**——0 和 NULL 是两件事。
            if "file_path" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN file_path TEXT")
            if "asr_chars" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN asr_chars INTEGER")
            if "asr_path" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN asr_path TEXT")
            # 转写失败原因（2026-11-24 加）。
            # **为什么需要它**：`asr_chars=0` 混了两种情况——「音频里没人说话」（该跳过）
            # 和「取不到音频/下载失败」（该修）。用户看到「转过但没出字」问了一句，
            # 一查发现是代理不通，而账本里只留个 0，什么线索都没有。
            if "asr_error" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN asr_error TEXT")
            # 外文标题的中文译名（2026-11-23）。**空串 = 不需要译**（本来就是中文，
            # 或模型判断这是导航页/用户页/编辑记录这类没内容的条目）。
            if "title_zh" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN title_zh TEXT")
            # 「我看过没有 / 我想留着」两列（2026-11-23，对标 Karakeep 的已读+收藏）。
            # **账本上千条，列表里翻的时候分不清哪些处理过** —— 这是实际痛点，
            # 不是抄功能：没有它，用户只能靠记忆。
            # 默认 0 = 未读 / 未收藏；用 0/1 而不是 NULL，省掉「空值算什么」的争论。
            if "read" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN read INTEGER DEFAULT 0")
            if "star" not in cols:
                self._db.execute("ALTER TABLE ledger ADD COLUMN star INTEGER DEFAULT 0")
            # queue 也要存 extra（2026-11-22）：热度、播放量这些是抓取时才知道的，
            # 不存进队列就等于白抓——判档那一步拿不到，账本也就没有。
            qcols = {r[1] for r in self._db.execute("PRAGMA table_info(queue)")}
            if "extra" not in qcols:
                self._db.execute("ALTER TABLE queue ADD COLUMN extra TEXT")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_ledger_run ON ledger(run)")
        except Exception as e:
            # 建表 / 加列失败 = 库结构不对，后面所有查询都会错。
            # 静默的话表现是「什么都返回空」，看起来像没数据
            _db_error(e, 'init_schema')

    def close(self):
        try:
            self._db.close()
        except Exception:
            pass

    # ── 去重 ──
    def is_seen(self, key):
        cur = self._db.execute("SELECT 1 FROM seen WHERE key=?", (key,))
        return cur.fetchone() is not None

    #: 同一源同一标题的去重窗口（小时）。**24 小时**的依据：
    #: 维基那种「同一页面一分钟内改三次」必须合并；而一篇真正被重写的文章
    #: 隔一天再看到是合理的。窗口太短挡不住修订潮，太长会吞掉真更新。
    SEEN_TITLE_HOURS = 24

    def _seen_recent_title(self, source, title):
        """同一源的同一标题，`SEEN_TITLE_HOURS` 内是否已经收过。

        和 `is_seen(key)` 的分工：那个按 URL 判（同一条内容），
        这个按「源 + 标题」判（**同一个东西的不同版本**）。
        Wikipedia 近期变更的 URL 带修订号，同一页面改 10 次 = 10 个 key，
        只有加上这一层才挡得住。

        ⚠️ **两处都要查**（2026-11-25 踩）：
        只查 `seen` 表是不够的 —— `push()` 只写 `queue`，`seen` 要等**判档之后**
        （`record()` → `mark_seen()`）才有记录。所以同一批抓取里连着来三条同标题，
        第一条进队列、后两条查 `seen` 查不到，照样全进。
        """
        t = (title or "").strip()
        if not t or not source:
            return False
        cut = int(time.time()) - self.SEEN_TITLE_HOURS * 3600
        tt = t[:300]
        try:
            # ① 已判过的（seen）
            cur = self._db.execute(
                "SELECT 1 FROM seen WHERE source=? AND title=? AND ts>=? LIMIT 1",
                (source, tt, cut))
            if cur.fetchone() is not None:
                return True
            # ② 还排在队里的（queue）—— 同一批抓取内的重复靠这条挡
            cur = self._db.execute(
                "SELECT 1 FROM queue WHERE source=? AND title=? AND ts>=? LIMIT 1",
                (source, tt, cut))
            return cur.fetchone() is not None
        except Exception:
            return False

    def mark_seen(self, key, source="", title="", tier=None):
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO seen(key,ts,source,title,tier) VALUES(?,?,?,?,?)",
                (key, int(time.time()), source, title[:300], tier))
            self._db.commit()
        except Exception as e:
            _db_error(e, 'mark_seen')

    # ── 队列 ──
    def push(self, item, max_queue=0):
        """进队列。**已见过的不重复进**。返回 True 表示真的进了。

        `max_queue > 0` 时超了就把**最旧的**挤出去：队列是待处理的工作台，
        不是归档——堆到几万条只会让「一轮最多评 N 条」永远追不上。

        ⚠️ **同一源的同一标题，短时间内只收一条**（2026-11-25 体检加）：
        `Wikipedia 近期变更` 这类源的 URL 带修订号，同一页面改一次就是一条新 URL、
        一条新 key —— 实测账本里 77 组重复、189 条记录全是这么来的，
        而判档是按条花钱的。**同一个页面十分钟里改五次，不值得判五遍。**
        """
        if self.is_seen(item.key):
            return False
        if self._seen_recent_title(item.source, item.title):
            return False
        try:
            self._db.execute(
                "INSERT OR IGNORE INTO queue(key,ts,source,title,url,summary,published,extra)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (item.key, int(time.time()), item.source, item.title[:300],
                 item.url, item.summary[:1500], item.published or "",
                 json.dumps(item.extra or {}, ensure_ascii=False)))
            self._db.commit()
            if int(max_queue or 0) > 0:
                self._trim(int(max_queue))
            return True
        except Exception:
            return False

    def _trim(self, cap):
        """队列超过 cap 条就删最旧的。**一条 SQL**，别在 Python 里数。"""
        try:
            self._db.execute(
                "DELETE FROM queue WHERE key IN ("
                "  SELECT key FROM queue ORDER BY ts DESC LIMIT -1 OFFSET ?)", (int(cap),))
            self._db.commit()
        except Exception as e:
            # 删不掉 = 队列会无限涨。静默的话只会看到「队列怎么一直这么大」
            _db_error(e, 'trim_queue')

    def pending(self, limit=30):
        """取待判档的条目。

        ⚠️ **排除账本里已有的 key**（2026-11-29 加）。
        正常情况下 `judge_pending` 判完会 `dequeue`，队列里不会留已判过的；
        但 `dequeue` 一旦失败（DB 锁之类），那条就**留在队列里**，下一轮又被取走
        **再判一次** —— 白花钱，而且（修好 ts 之前）会让它「从昨天跑到今天」。

        这个 `NOT IN` 是防御：**队列和账本不一致时，以账本为准** ——
        已经判出结论的内容不该再判。代价是一次带主键索引的子查询，几毫秒。
        """
        cur = self._db.execute(
            "SELECT key,source,title,url,summary,published,extra FROM queue"
            " WHERE key NOT IN (SELECT key FROM ledger)"
            " ORDER BY ts LIMIT ?", (int(limit),))
        out = []
        for r in cur.fetchall():
            try:
                ex = json.loads(r[6]) if r[6] else {}
            except Exception:
                ex = {}
            out.append({"key": r[0], "source": r[1], "title": r[2], "url": r[3],
                        "summary": r[4], "published": r[5], "extra": ex})
        return out

    def dequeue(self, key):
        try:
            self._db.execute("DELETE FROM queue WHERE key=?", (key,))
            self._db.commit()
        except Exception as e:
            _db_error(e, 'dequeue')

    def queue_size(self):
        """队列里**真正待判**的条数（2026-11-29 改）。

        排除账本里已有的 key —— 和 `pending()` 用同一个口径。
        否则 `dequeue` 失败留下的残留在队列里，会让界面显示的数字虚高，
        而 `pending()` 又不会去判它们：**用户看到「队列 121 条」，实际可判的更少**。
        """
        return self._db.execute(
            "SELECT COUNT(*) FROM queue"
            " WHERE key NOT IN (SELECT key FROM ledger)").fetchone()[0]

    # ── 账本 ──
    def record(self, item, tier, why, note_path="", cluster="", run="", summary="",
               file_path="", asr_chars=None, asr_path="", title_zh="",
               asr_error=""):
        # 热度从 item.extra 里拿（源抓取时放的）。取不到 → None，不是 0。
        hot = None
        try:
            hv = (item.extra or {}).get("hot")
            hot = int(hv) if hv is not None else None
        except Exception as e:
            hot = None
            _db_error(e, 'record_hot')
        try:
            # ⚠️ **重判时保留原来的 `ts`**（2026-11-29 修）。
            #
            # 原来是 `INSERT OR REPLACE`，主键 `key` 撞了就**整行替换**，
            # 包括 `ts` —— 于是同一条被判第二次时，它会「从昨天跑到今天」。
            # 实测代价：11-25 的日报写「判了 419 条」，而账本复算只有 415 条，
            # 差的 4 条就是这么移走的（还有 1 个 2 档变 1 档、3 个 1 档消失的错觉）。
            #
            # 为什么会重判：`dequeue` 失败时那条留在队列里，下一轮又被拿走再判一次。
            # `ts` 的语义是「这条是哪天进来的」，不该被「又判了一次」改写。
            #
            # 用 `ON CONFLICT(key) DO UPDATE`：**除 ts 外全部更新**
            # （重判得到的新结论仍然覆盖旧的），但**时间线不动**。
            self._db.execute(
                "INSERT INTO ledger(key,ts,source,title,url,tier,why,note_path,"
                "cluster,run,summary,hot,file_path,asr_chars,asr_path,title_zh,"
                "asr_error)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET"
                "   source=excluded.source, title=excluded.title, url=excluded.url,"
                "   tier=excluded.tier, why=excluded.why, note_path=excluded.note_path,"
                "   cluster=excluded.cluster, run=excluded.run, summary=excluded.summary,"
                "   hot=excluded.hot, file_path=excluded.file_path,"
                "   asr_chars=excluded.asr_chars, asr_path=excluded.asr_path,"
                "   title_zh=excluded.title_zh, asr_error=excluded.asr_error",
                (item.key, int(time.time()), item.source, item.title[:300],
                 item.url, tier, (why or "")[:120], note_path, (cluster or "")[:40],
                 (run or "")[:32], (summary or item.summary or "")[:2000], hot,
                 file_path or "",
                 int(asr_chars) if asr_chars is not None else None,
                 asr_path or "", (title_zh or "")[:200],
                 (asr_error or "")[:200]))
            self._db.commit()
        except Exception as e:
            # 写账本失败 = 这条在列表里看不到，必须留痕
            _db_error(e, 'record')
        self.mark_seen(item.key, item.source, item.title, tier)

    def cluster_counts(self, limit=300):
        """最近 N 条按 cluster 计数 → [(cluster, n)]，次数多的在前。"""
        rows = self._db.execute(
            "SELECT cluster, COUNT(*) c FROM ("
            "  SELECT cluster FROM ledger WHERE cluster IS NOT NULL AND cluster != ''"
            "  ORDER BY ts DESC LIMIT ?"
            ") GROUP BY cluster ORDER BY c DESC", (int(limit),)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def record_source_run(self, run, source, ok, got=0, new=0, reason=""):
        """记一条「这个源这一轮抓得怎么样」（2026-11-24）。

        和 `ledger` 的分工：ledger 记**成果**（判过档的内容），这里记**尝试**（抓没抓到）。
        两者都要有，才能区分「抓到但都低分」和「压根没抓到」——
        前者该淘汰，后者该报警，而它们在只有成果表的时候长得一模一样。
        """
        try:
            self._db.execute(
                "INSERT INTO source_runs(ts,run,source,ok,got,new,reason)"
                " VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), str(run or ""), str(source or ""),
                 1 if ok else 0, int(got or 0), int(new or 0), str(reason or "")[:200]))
            self._db.commit()
            # **顺带清理旧记录**（2026-11-25 体检）：
            # 这张表每轮写 20+ 条（每个源一条），一天 96 轮 ≈ 2100 条，一年 77 万条，
            # 而 `source_run_stats` 每次都要扫 7 天 —— 不清会越来越慢。
            # 用「秒数取模」而不是 random：确定性好、不用 import random、也不会突发连清。
            if int(time.time()) % 97 == 0:
                self._prune_source_runs(keep_days=30)
        except Exception:
            pass    # 记录失败不该影响抓取本身

    def _prune_source_runs(self, keep_days=30):
        """删掉 `source_runs` 里超过 `keep_days` 的记录。

        为什么是 30 天：`source_run_stats(days=7)` 只查 7 天，
        `evolve_sources` 的 `fail_streak` 也只看最近几次 —— 30 天足够回答
        「这个源最近是不是一直挂」。
        """
        try:
            cut = int(time.time()) - int(keep_days) * 86400
            n = self._db.execute(
                "DELETE FROM source_runs WHERE ts < ?", (cut,)).rowcount
            self._db.commit()
            return n or 0
        except Exception:
            return 0

    def source_run_stats(self, days=14):
        """按源统计**尝试**：跑了几轮、几轮失败、最近连续失败几次。

        `fail_streak` 才是「这个源是不是挂了」的判据；
        淘汰看的是 ledger 侧的零产出（抓到了但没价值），两件事分开。
        """
        since = int(time.time()) - int(days) * 86400
        out = {}
        try:
            rows = self._db.execute(
                "SELECT source, run, ts, ok, reason FROM source_runs WHERE ts>=? "
                "ORDER BY ts DESC", (since,)).fetchall()
        except Exception:
            return out
        for src, run, ts, ok, reason in rows:
            d = out.setdefault(src, {"runs": set(), "fails": 0, "tries": 0,
                                     "last_fail_ts": 0, "fail_streak": 0,
                                     # `last_ts` = 最后一次**尝试**（不管成功失败），
                                     # 2026-11-26 加：给「源级最小抓取间隔」用 ——
                                     # 光有 last_fail_ts 判断不出「多久没抓过」。
                                     "last_ts": 0,
                                     # `last_reason` = 最近一次**失败**的原因（2026-11-26 加）。
                                     # 光说「连续失败 49 次」用户不知道为什么、也不知道该不该管
                                     # ——带上「风控校验失败」「HTTP 412」这种，他才知道
                                     # 是 B站 拦了我们，不是软件坏了。
                                     "last_reason": "", "_open": True})
            d["runs"].add(run or ("t%d" % (int(ts or 0) // 60)))
            d["tries"] += 1
            if int(ts or 0) > int(d["last_ts"] or 0):
                d["last_ts"] = int(ts or 0)
            if not ok:
                d["fails"] += 1
                if not d["last_reason"]:
                    d["last_reason"] = reason or ""
                if d["_open"]:
                    d["fail_streak"] += 1
                    if not d["last_fail_ts"]:
                        d["last_fail_ts"] = ts or 0
            else:
                d["_open"] = False
        for d in out.values():
            d["runs"] = len(d["runs"])
            d.pop("_open", None)
            # **成功率**（2026-11-26 加）：`fail_streak` 只说明「现在连着失败几次」，
            # 分不清「偶发抖动」和「稳定失效」—— 前者成功率 80%，后者 0%。
            # 用户要知道「该不该换这个源」，看的是成功率，不是连续失败数。
            d["ok_rate"] = (round((d["tries"] - d["fails"]) * 100.0 / d["tries"])
                            if d["tries"] else None)
        return out

    @staticmethod
    def _fold_stats(rows, min_tier=2, strip_prefix=""):
        """把 `(source, run, ts, tier)` 折叠成「按名字」的统计。

        方向统计和来源统计只差一个过滤条件，折叠逻辑共用这一份——
        两份各写一遍，改口径时必然漏掉一边。
        """
        per = {}
        for src, run, ts, tier in rows:
            name = src[len(strip_prefix):] if strip_prefix and src.startswith(strip_prefix) else src
            rk = run or ("t%d" % (int(ts or 0) // 60))   # 老数据：同一分钟算一轮
            d = per.setdefault(name, {})
            cell = d.setdefault(rk, {"t0": ts or 0, "hits": 0, "n": 0})
            cell["t0"] = min(cell["t0"], ts or 0)
            cell["n"] += 1
            if int(tier or 0) >= int(min_tier):
                cell["hits"] += 1

        out = []
        for name, runs in per.items():
            ordered = sorted(runs.values(), key=lambda c: c["t0"], reverse=True)
            zero = 0
            for c in ordered:
                if c["hits"]:
                    break
                zero += 1
            out.append({"name": name, "runs": len(ordered),
                        "tries": sum(c["n"] for c in runs.values()),
                        "hits": sum(c["hits"] for c in runs.values()),
                        "zero_streak": zero,
                        "rate": (sum(c["hits"] for c in runs.values())
                                 / max(1, sum(c["n"] for c in runs.values())))})
        out.sort(key=lambda x: (-x["hits"], -x["tries"]))
        return out

    def direction_stats(self, days=14, min_tier=2):
        """按「抓取方向」统计：跑了几轮、出了几篇。`rate` = 产出 ÷ 尝试。

        方向源的名字约定是 `方向·<关键词>`（见 `pipeline.fetch_all`）——
        这样不用另建表，账本就能反推出方向的表现。

        返回 `[{name, runs, tries, hits, zero_streak, rate}]`。

        ⚠️ **没有记录的轮次统计不出来**——源抓取失败时一条 item 都不产生。
        所以这里算的是「试过但没货」，不是「没试」。
        """
        since = int(time.time()) - int(days) * 86400
        rows = self._db.execute(
            "SELECT source, run, ts, tier FROM ledger"
            " WHERE ts>=? AND source LIKE '方向·%'", (since,)).fetchall()
        return self._fold_stats(rows, min_tier=min_tier, strip_prefix="方向·")

    def source_stats(self, days=14, min_tier=2):
        """按「配置里的数据源」统计——**排除 `方向·` 那批**。

        为什么排除：方向是靠临时源实现的（每次抓取现造一个 `方向·<kw>`），
        它们归方向池管。混进来的话，来源配额会把「心理」这个方向当成一个数据源去调 quota。

        返回同 `direction_stats`：`[{name, runs, tries, hits, zero_streak, rate}]`。
        """
        since = int(time.time()) - int(days) * 86400
        rows = self._db.execute(
            "SELECT source, run, ts, tier FROM ledger"
            " WHERE ts>=? AND (source NOT LIKE '方向·%' OR source IS NULL)",
            (since,)).fetchall()
        stats = self._fold_stats(rows, min_tier=min_tier)

        # **把「尝试」那侧的统计合进来**（2026-11-24）。
        #
        # `_fold_stats` 只能看到「有记录的轮次」——抓取失败时一条 item 都不产生，
        # 那轮在账本里没有任何痕迹。后果有两个方向：
        #   · `runs` 少算（GitHub Trending 显示"跑了 3 轮"，实际跑了几十轮）
        #   · **长期抓不到的源永远不会被淘汰**（zero_streak 不涨），也不报警
        # `source_runs` 记了每一轮的尝试（成功/失败都记），这里把它并进来：
        #   runs        → 用尝试侧的（才是真实轮数）
        #   fail_streak → 新增字段，供 `evolve_sources` 判断「这个源是不是挂了」
        run_stats = self.source_run_stats(days=days)
        by_name = {x["name"]: x for x in stats}
        for name, rs in run_stats.items():
            cur = by_name.get(name)
            if cur is None:
                # 只有失败记录、没有任何产出的源：也要出现在统计里，
                # 否则它永远不会被 `evolve_sources` 看到（那正是「挂了但没人管」）。
                cur = {"name": name, "runs": 0, "tries": 0, "hits": 0,
                       "zero_streak": 0, "rate": 0.0}
                stats.append(cur)
                by_name[name] = cur
            cur["runs"] = max(int(cur.get("runs") or 0), int(rs.get("runs") or 0))
            cur["fails"] = int(rs.get("fails") or 0)
            cur["fail_streak"] = int(rs.get("fail_streak") or 0)
            cur["last_fail_ts"] = int(rs.get("last_fail_ts") or 0)
        return stats

    def recent(self, limit=60, days=0):
        """最近的内容：**判过的（ledger）+ 待判的（queue）**，按时间倒序合并。

        为什么要合并：只给 ledger 的话，刚抓完还没判的那批在界面上看不见——
        「抓取」按下去什么都没有，用户会以为没抓到。

        `days > 0` 时按**时间窗**取（不是按条数）：上面三张卡片是
        `/api/stats?days=7` 算的，列表被 `limit` 截断就会出现
        「深度 12 条、列表只显示 2 条」（2026-11-22 用户发现）。
        **同一屏的两个数必须同口径。**
        """
        lim = int(limit)
        cutoff = int(time.time()) - int(days) * 86400 if int(days or 0) > 0 else 0
        if cutoff:
            # 时间窗模式：条数放宽（这里给 5 倍），由 days 管住范围
            lim = max(lim, 5000)
        out = []
        seen = set()
        _w = (" AND ts >= %d" % cutoff) if cutoff else ""
        for r in self._db.execute(
                "SELECT key,ts,source,title,url,tier,why,note_path,file_path,asr_chars,asr_path,title_zh,read,star,asr_error FROM ledger"
                " WHERE 1=1" + _w + " ORDER BY ts DESC LIMIT ?", (lim,)):
            out.append({"key": r[0], "ts": r[1], "source": r[2], "title": r[3],
                        "url": r[4], "tier": r[5], "why": r[6] or "",
                        "note_path": r[7] or "",
                        "file_path": r[8] or "",
                        "asr_chars": r[9],
                        "asr_path": r[10] or "",
                        "title_zh": r[11] or "",
                        "read": int(r[12] or 0),
                        "star": int(r[13] or 0),
                        "asr_error": r[14] or "",
                        "kind": "ledger"})
            seen.add(r[0])
        for r in self._db.execute(
                "SELECT key,ts,source,title,url FROM queue"
                " WHERE 1=1" + _w + " ORDER BY ts DESC LIMIT ?", (lim,)):
            if r[0] in seen:
                continue
            out.append({"key": r[0], "ts": r[1], "source": r[2], "title": r[3],
                        "url": r[4], "tier": None, "why": "",
                        "note_path": "", "kind": "queue"})
        out.sort(key=lambda x: x["ts"] or 0, reverse=True)
        return out[:lim]

    def mark(self, key, read=None, star=None):
        """给一条内容打「已读 / 收藏」标记（2026-11-23）。

        **只更新传了的那个字段**——传 `read` 不动 `star`，反之亦然。
        两个都传 None 就直接返回 False，不发 SQL（否则会拼出空的 SET）。

        为什么用 0/1 不用 NULL：这里「没标记过」和「明确标成未读」没有区别，
        两种状态就够了。**不像 `asr_chars` 那种「没转 / 转了但空」必须分开的场合。**
        """
        sets, vals = [], []
        if read is not None:
            sets.append("read = ?")
            vals.append(1 if read else 0)
        if star is not None:
            sets.append("star = ?")
            vals.append(1 if star else 0)
        if not sets:
            return False, {"read": 0, "star": 0}
        vals.append(key)
        cur = self._db.execute(
            "UPDATE ledger SET " + ", ".join(sets) + " WHERE key = ?", vals)
        self._db.commit()
        if cur.rowcount == 0:
            # queue 里的条目还没进账本，标不了——如实返回，别假装成功
            return False, {"read": 0, "star": 0}
        row = self._db.execute(
            "SELECT read, star FROM ledger WHERE key = ?", (key,)).fetchone()
        return True, {"read": int(row[0] or 0), "star": int(row[1] or 0)}

    def mark_counts(self):
        """顶部要显示「未读 N / 收藏 M」——这两个数决定用户从哪儿开始看。"""
        r = self._db.execute(
            "SELECT SUM(CASE WHEN read=0 THEN 1 ELSE 0 END),"
            "       SUM(CASE WHEN star=1 THEN 1 ELSE 0 END) FROM ledger").fetchone()
        return {"unread": int(r[0] or 0), "starred": int(r[1] or 0)}

    def stats(self, days=7):
        since = int(time.time()) - days * 86400
        rows = self._db.execute(
            "SELECT source, tier, COUNT(*) FROM ledger WHERE ts>=?"
            " GROUP BY source, tier ORDER BY source", (since,)).fetchall()
        return [{"source": r[0], "tier": r[1], "n": r[2]} for r in rows]

    def report_data(self, ts_from, ts_to, min_tier=2, top_n=15):
        """日报要的数据——一次查齐，别让上层拼五次 SQL。

        返回 dict：`runs`（跑了多少轮）/ `judged`（判过多少条）/ `by_tier` /
        `notes`（真正写了笔记的条数）/ `clusters` / `sources` / `top`（值得看的）。

        ⚠️ **`notes` 只数 `note_path` 非空的**：判档是免费的，写盘才代表真产出。
        混在一起会让「没配笔记库目录」的日报看起来和正常的一天一样。
        """
        a, b = int(ts_from), int(ts_to)
        run_ids = {r[0] for r in self._db.execute(
            "SELECT DISTINCT run FROM ledger WHERE ts>=? AND ts<? AND run IS NOT NULL AND run!=''",
            (a, b))}
        by_tier = {1: 0, 2: 0, 3: 0}
        sources, clusters = {}, {}
        judged = notes = 0
        for src, tier, cl, np_, n in self._db.execute(
                "SELECT source, tier, cluster, note_path, COUNT(*) FROM ledger"
                " WHERE ts>=? AND ts<? GROUP BY source, tier, cluster,"
                " (CASE WHEN note_path IS NULL OR note_path='' THEN 0 ELSE 1 END)",
                (a, b)):
            t = int(tier or 0)
            if t in by_tier:
                by_tier[t] += n
            judged += n
            if np_:
                notes += n
            s = sources.setdefault(src or "?", {"tries": 0, "hits": 0})
            s["tries"] += n
            if t >= min_tier:
                s["hits"] += n
                if cl:
                    clusters[cl] = clusters.get(cl, 0) + n

        top = []
        for r in self._db.execute(
                "SELECT title, url, tier, cluster, source, note_path, title_zh"
                " FROM ledger"
                " WHERE ts>=? AND ts<? AND tier>=? ORDER BY tier DESC, ts DESC LIMIT ?",
                (a, b, min_tier, int(top_n))):
            top.append({"title": r[0], "url": r[1], "tier": r[2],
                        "cluster": r[3] or "", "source": r[4] or "",
                        "note_path": r[5] or "",
                        # 外文标题的中文译名（2026-11-23）。日报是最后一个接它的输出口。
                        "title_zh": r[6] or ""})

        return {
            "runs": len(run_ids),
            "judged": judged,
            "by_tier": by_tier,
            "notes": notes,
            "clusters": sorted(clusters.items(), key=lambda kv: -kv[1]),
            "sources": sorted(sources.items(), key=lambda kv: -kv[1]["hits"]),
            "top": top,
        }

    def note_stats(self):
        """写过多少篇笔记、最后一次什么时候。**只算 note_path 非空的**。

        ⚠️ 2026-11-22 之前 `judge_pending` 是「先 record 再写笔记」，`note_path`
        传进去时还是空的，所以老记录的 note_path 全是空串——这个数只对改版后准。
        """
        try:
            n, last = self._db.execute(
                "SELECT COUNT(*), MAX(ts) FROM ledger"
                " WHERE note_path IS NOT NULL AND note_path != ''").fetchone()
            return {"count": int(n or 0), "last_ts": int(last or 0)}
        except Exception:
            return {"count": 0, "last_ts": 0}

    def search(self, query, limit=20, min_tier=0, days=0):
        """在账本里按关键词搜——**给「查资料先问本地」用的**。

        搜 `title` / `summary` / `why` 三个字段。用 `LIKE` 模糊匹配而不是全文索引：
        几百到几万条的量级 `LIKE` 够快，而且不引入依赖。

        返回 `items`（命中列表）/ `total`（命中总数）/ `note`（覆盖面说明）/ `scanned`。

        ⚠️ **老数据没有 `summary`**（2026-11-22 之前判档不存摘要），那些只能按标题命中。
        这一点要让调用方知道——别让它以为「搜不到 = 本地没这内容」。
        """
        q = (query or "").strip()
        if not q:
            return {"items": [], "total": 0, "note": "查询为空", "scanned": 0}
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        where = ["(title LIKE ? OR summary LIKE ? OR why LIKE ?)"]
        args = [like, like, like]
        if min_tier:
            where.append("tier >= ?")
            args.append(int(min_tier))
        if days:
            where.append("ts >= ?")
            args.append(int(time.time()) - int(days) * 86400)
        w = " AND ".join(where)
        try:
            total = self._db.execute(
                "SELECT COUNT(*) FROM ledger WHERE " + w, args).fetchone()[0]
            rows = self._db.execute(
                "SELECT title,url,tier,cluster,source,why,summary,note_path,ts FROM ledger"
                " WHERE " + w + " ORDER BY tier DESC, ts DESC LIMIT ?",
                args + [int(limit)]).fetchall()
        except Exception as e:
            return {"items": [], "total": 0, "note": "查询失败：%r" % e, "scanned": 0}
        items = [{
            "title": r[0] or "", "url": r[1] or "", "tier": int(r[2] or 0),
            "cluster": r[3] or "", "source": r[4] or "", "why": r[5] or "",
            "summary": (r[6] or "")[:600], "note_path": r[7] or "", "ts": int(r[8] or 0),
        } for r in rows]
        try:
            with_sum = self._db.execute(
                "SELECT COUNT(*) FROM ledger WHERE summary IS NOT NULL AND summary != ''"
            ).fetchone()[0]
            alln = self._db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        except Exception:
            with_sum = alln = 0
        note = "账本共 %d 条，其中 %d 条有摘要可做内容匹配" % (alln, with_sum)
        if with_sum < alln:
            note += "（其余是早期数据，只能按标题命中）"
        return {"items": items, "total": int(total or 0), "note": note,
                "scanned": int(alln or 0)}
