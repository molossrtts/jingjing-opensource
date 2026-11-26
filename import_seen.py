# -*- coding: utf-8 -*-
"""把鱼塘的 `seen.md` 导入 patrol 的 `seen` 表（接替鱼塘的第一步）。

**为什么要迁**：`seen.md` 387KB，每轮全量读 + 全量写回；patrol 用 sqlite 按主键查。
迁完之后，patrol 抓 B站 不会重复抓鱼塘已经看过的视频。

**只导入「看过」的 BV**，不导入评论记录表（那张表是「发过评论」的痕迹，
和「看过没有」是两个概念——混在一起会让判重把手动评论过的视频也当成普通看过）。

用法：
    python -m patrol.import_seen [seen.md 路径] [patrol.db 路径]
    python -m patrol.import_seen --dry              # 只统计，不写库
"""
import hashlib
import os
import re
import sqlite3
import sys
import time

_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def key_for_bvid(bvid):
    """与 `Item.key` 的规则保持一致：url 的 sha1 前 16 位，前缀 u:。"""
    url = "https://www.bilibili.com/video/" + bvid
    return "u:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _ts_of_line(line):
    m = _DATE_RE.search(line)
    if not m:
        return 0
    try:
        return int(time.mktime(time.strptime("%s-%s-%s" % m.groups(), "%Y-%m-%d")))
    except Exception:
        return 0


def _title_of_line(line):
    parts = [p.strip() for p in line.split("|")]
    # 形如 "- 2026-10-31 | BVxxx | 标题 | UP | 状态"
    if len(parts) >= 3 and _BV_RE.search(parts[1] or ""):
        t = parts[2]
        # ⚠️ 评论表格是 `| BV | rpid | root | 时间 | 正文 |`：
        # parts[2] 是纯数字的 rpid，**不是标题**。早先把 rpid 当成 title 存进去了。
        if t.isdigit():
            return ""
        return t[:200]
    return ""


def parse(path):
    """→ [(bvid, ts, title)]，按出现顺序去重。"""
    seen = set()
    out = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            for m in _BV_RE.finditer(line):
                b = m.group(1)
                if b in seen:
                    continue
                seen.add(b)
                out.append((b, _ts_of_line(line), _title_of_line(line)))
    return out


def default_db():
    """没给 db 路径时，按 patrol 的默认规则推（账本同级 patrol.db）。"""
    try:
        from . import config as C
        cfg = C.load()
        outp = cfg.get("output") or {}
        return outp.get("db") or os.path.join(
            os.path.dirname(outp.get("ledger") or "tmp/x"), "patrol.db")
    except Exception:
        return ""


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    dry = "--dry" in argv
    argv = [a for a in argv if a != "--dry"]

    src = argv[0] if argv else os.path.expanduser(r"~\.dsh\bili-duty\seen.md")
    db = argv[1] if len(argv) > 1 else default_db()

    if not os.path.exists(src):
        print("找不到 seen.md：%s" % src, file=sys.stderr)
        return 2
    if not dry and (not db or not os.path.dirname(db)):
        print("推导不出 patrol.db 路径，请第二个参数传", file=sys.stderr)
        return 2

    rows = parse(src)
    print("从 %s 解析到 %d 个 BV（去重后）" % (src, len(rows)))
    if dry:
        print("[dry] 不写库。示例：")
        for b, ts, t in rows[:3]:
            print("  %s  key=%s  ts=%s  %s" % (b, key_for_bvid(b), ts, t[:30]))
        return 0

    os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
    con = sqlite3.connect(db, timeout=10)
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS seen (
            key TEXT PRIMARY KEY, ts INTEGER NOT NULL,
            source TEXT, title TEXT, tier INTEGER)""")
        added = 0
        for b, ts, t in rows:
            cur = con.execute(
                "INSERT OR IGNORE INTO seen(key,ts,source,title,tier) VALUES(?,?,?,?,?)",
                (key_for_bvid(b), ts, "bili", t, None))
            added += cur.rowcount
        con.commit()
        total = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    finally:
        con.close()
    print("导入完成：新增 %d 条，seen 表共 %d 条（库：%s）" % (added, total, db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
