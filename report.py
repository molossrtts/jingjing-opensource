"""report —— 从 pipeline.py 拆出"""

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



def daily_report(cfg, store, log=print, day=None):
    """生成某一天的巡检日报（markdown 文本）。默认 **昨天**。

    「不用会话提醒」最直接的一环：软件自己把昨天的事写成一份东西，
    而不是等人打开对话问「昨晚怎么样」。

    返回 (路径, 文本)；没配目录或没数据时路径是空串。
    """
    outp = cfg.get("output") or {}
    root = (outp.get("report_root") or "").strip() or (outp.get("notes_root") or "").strip()
    if not root:
        return "", ""            # 和写笔记同规矩：没配目录就不产出，别丢进临时目录假装写了

    today = time.localtime()
    if day is None:
        y = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
        t0, t1 = y - 86400, y
        dstr = time.strftime("%Y-%m-%d", time.localtime(t0))
    else:
        dstr = str(day)
        t0 = int(time.mktime(time.strptime(dstr + " 00:00:00", "%Y-%m-%d %H:%M:%S")))
        t1 = t0 + 86400

    min_tier = int(((cfg.get("judge") or {}).get("min_tier")) or 2)
    try:
        d = store.report_data(t0, t1, min_tier=min_tier)
    except Exception as e:
        log("[report] 取数据失败：%r" % e)
        return "", ""

    if not d["judged"] and not d["runs"]:
        return "", ""            # 那天什么都没跑，不生成空日报

    lines = (_report_head(dstr, d) + _report_clusters(d)
             + _report_sources(d) + _report_top(d))
    text = "\n".join(lines).rstrip() + "\n"
    # 主目录写不进就换 fallback_root（同 _try_write 的规矩：降级必须留痕）
    fbr = (outp.get("fallback_root") or "").strip()
    cands = [root] + ([fbr] if fbr and fbr != root else [])
    for i, base in enumerate(cands):
        try:
            rdir = os.path.join(base, "_日报")
            os.makedirs(rdir, exist_ok=True)
            path = os.path.join(rdir, dstr + ".md")
            with io.open(path, "w", encoding="utf-8") as f:
                f.write(text)
            if i > 0:
                log("[降级] 日报没进笔记库，落到了 %s" % path)
            return path, text
        except Exception as e:
            log("[report] 写盘失败（%s）：%r" % (base, e))
    return "", text



def maybe_daily_report(cfg, store, log=print):
    """每天过了 `report_hour` 之后，第一次跑到就生成昨天的日报。

    **幂等**：文件已经在就跳过——所以每轮都调用没关系，不用额外记状态。
    给 auto 循环用：它是每 N 分钟醒一次，没有「早上 7 点」这个概念，
    只能靠「过点了 + 还没写过」来判断。
    """
    outp = cfg.get("output") or {}
    if not outp.get("daily_report", True):
        return ""
    hour = int(outp.get("report_hour") or 7)
    if time.localtime().tm_hour < hour:
        return ""
    root = (outp.get("report_root") or "").strip() or (outp.get("notes_root") or "").strip()
    if not root:
        return ""
    y = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    dstr = time.strftime("%Y-%m-%d", time.localtime(y - 86400))
    path = os.path.join(root, "_日报", dstr + ".md")
    if os.path.exists(path):
        return ""
    try:
        p, _t = daily_report(cfg, store, log=log)
        if p:
            log("[report] 日报已生成：%s" % p)
        return p
    except Exception as e:
        log("[report] 生成日报失败：%r" % e)
        return ""







def _report_head(dstr, d):
    """标题 + 一句话 + 数据表 + 必要警告。**纯函数**：只读 `d`，不碰磁盘。"""
    bt = d["by_tier"]
    # ⚠️ 老数据没有 `run` 字段 → runs 会是 0，而 judged 有几十条。
    # 直接印「跑了 0 轮，判了 48 条」会让人以为坏了，所以整句分开写。
    if d["runs"]:
        head = "跑了 %d 轮，判了 %d 条，出 %d 篇（3 档 %d / 2 档 %d）" % (
            d["runs"], d["judged"], d["notes"], bt.get(3, 0), bt.get(2, 0))
    else:
        head = "判了 %d 条，出 %d 篇（3 档 %d / 2 档 %d）—— 这批数据没有轮次记录" % (
            d["judged"], d["notes"], bt.get(3, 0), bt.get(2, 0))
    lines = [
        "# 巡检日报 %s" % dstr,
        "",
        "**一句话**：" + head,
        "",
        "| 项 | 值 |",
        "|---|---|",
        "| 轮次 | %s |" % (d["runs"] if d["runs"] else "—（这批数据没有轮次记录）"),
        "| 判档 | %d 条 |" % d["judged"],
        "| 写了笔记 | %d 篇 |" % d["notes"],
        "| 3 档 / 2 档 / 1 档 | %d / %d / %d |" % (bt.get(3, 0), bt.get(2, 0), bt.get(1, 0)),
        "",
    ]
    if not d["notes"]:
        lines += ["> ⚠️ 今天判出内容但**一篇笔记都没写**——检查「笔记库根目录」是不是没配。", ""]
    return lines



def _report_clusters(d):
    """各簇产出。

    ⚠️ **没簇信息时要说明白**（2026-11-22）：更早的数据判档时没记 `cluster`（全是 None），
    日报于是**静默少一整段**——看的人会以为「那天内容没有分类」，
    其实只是旧数据没这个字段。空着不解释，等于把数据缺陷藏起来。
    """
    if not d["clusters"]:
        if d.get("judged"):
            return ["## 各簇产出", "",
                    "（这批数据没有簇信息——早期判档没记 `cluster`，不是那天没内容）", ""]
        return []
    lines = ["## 各簇产出", ""]
    for cl, n in d["clusters"][:15]:
        lines.append("- %s：%d" % (cl, n))
    lines.append("")
    return lines



def _report_sources(d):
    """来源表现——**带产出率**，因为「抓得多」和「出得来」是两件事。"""
    if not d["sources"]:
        return []
    lines = ["## 来源表现", "", "| 源 | 判过 | 产出 | 产出率 |", "|---|---|---|---|"]
    for nm, st in d["sources"][:15]:
        tries = max(1, st["tries"])
        lines.append("| %s | %d | %d | %.0f%% |"
                     % (nm, st["tries"], st["hits"], 100.0 * st["hits"] / tries))
    lines.append("")
    return lines



def _report_top(d):
    """值得看的清单——带链接和档位，这是「人真的会点进去」的那一段。"""
    if not d["top"]:
        return []
    lines = ["## 值得看", ""]
    for i, it in enumerate(d["top"], 1):
        tag = "%d 档" % it["tier"]
        cl = (" · " + it["cluster"]) if it["cluster"] else ""
        url = it["url"] or ""
        # 有中文译名就用中文，原文用括号跟在后面（日报是给人扫的，不是给机器读的）
        zh = (it.get("title_zh") or "").strip()
        if zh:
            show = ("%s（%s）" % (zh, it["title"])) if zh != it["title"] else zh
        else:
            show = it["title"]
        head = "[%s](%s)" % (show, url) if url else show
        lines.append("%d. %s — %s%s" % (i, head, tag, cl))
    lines.append("")
    return lines
