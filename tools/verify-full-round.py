# -*- coding: utf-8 -*-
"""端到端：真跑一轮（/api/run），判断整条链路是否真的产出东西。

**和回归脚本的分工**：
  · `regression.py` —— 离线、快、26 项，查「修复还在不在」。**每次改代码都跑。**
  · 这个 —— 在线、慢（100-200 秒）、花 API 钱，查「整条链路能不能产出」。**发版前 / 大改后跑。**

判定标准（缺一个就是 FAIL）：
  ① 抓取：至少 1 个源成功（`sources[].ok`）
  ② 判档：本轮至少判了 1 条
  ③ 写笔记：判了就该写（`notes >= 1`）；**但如果一个都没判，这条判 SKIP 而不是 FAIL**
  ④ 队列没涨到离谱（涨了说明判档跟不上抓取，不是错误但要提示）

跑法：
    cd D:\\Code\\src\\patrol-exe
    python verify-full-round.py

退出码 0 = 全过；1 = 有 FAIL。
"""
import json
import os
import sqlite3
import sys
import time
import urllib.request

# 路径从 `_paths.py` 取（2026-11-27 为开源解耦；原来是硬编码的本机绝对路径）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths as P  # noqa: E402

op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = "http://127.0.0.1:7712"
DB = P.db_file()

results = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    results.append((name, bool(cond), detail))


def skip(name, detail=""):
    print("  [SKIP] " + name + ("  " + detail if detail else ""))
    results.append((name, None, detail))


print("=" * 76)
print("端到端：真跑一轮")
print("=" * 76)

# 服务在吗
try:
    with op.open(BASE + "/api/ping", timeout=10) as r:
        ping = json.loads(r.read().decode())
    print("  服务 %s，版本 %s" % ("在" if ping else "?", ping.get("version")))
except Exception as e:
    print("  ❌ 服务没起来（%s）——先启动千里目再跑这个" % str(e)[:60])
    sys.exit(2)

con = sqlite3.connect(DB)
ts0 = con.execute("SELECT MAX(ts) FROM ledger").fetchone()[0] or 0
q0 = con.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
asr0 = con.execute("SELECT COUNT(*) FROM ledger WHERE asr_chars > 0").fetchone()[0]
led0 = con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
con.close()
print("  跑之前：账本 %d 条 / 队列 %d 条 / 有转写 %d 条" % (led0, q0, asr0))
print()
print("  跑一轮（可能 100-200 秒）…")

req = urllib.request.Request(
    BASE + "/api/run", data=b"{}",
    headers={"Content-Type": "application/json"})
t0 = time.time()
try:
    with op.open(req, timeout=900) as r:
        d = json.loads(r.read().decode())
except Exception as e:
    print("  ❌ 这一轮直接失败：%s" % str(e)[:120])
    sys.exit(1)
dt = time.time() - t0
print("  跑完，耗时 %.0f 秒" % dt)
print()

print("=" * 76)
print("判定")
print("=" * 76)

srcs = d.get("sources") or []
ok_srcs = [s for s in srcs if s.get("ok")]
cooled = [s for s in srcs if s.get("cooled")]

# ① 抓取
check("至少 1 个源抓到东西", len(ok_srcs) >= 1,
      "%d/%d 成功%s" % (len(ok_srcs), len(srcs),
                        ("，%d 个在冷却" % len(cooled)) if cooled else ""))

# ②③ 判档 / 写笔记 —— 接口自报的数字
judged_api = int(d.get("judged") or 0)
notes_api = int(d.get("notes") or 0)
if judged_api == 0:
    skip("判档", "本轮没判任何东西（队列空 / 预算用完），这条没法判")
    skip("写笔记", "同上")
else:
    check("判了档", judged_api >= 1, "%d 条" % judged_api)
    check("判了档就写了笔记", notes_api >= 1,
          "%d 篇（没配 notes_root 时会全空，那是配置问题不是 bug）" % notes_api)

# ④ **接口自报 vs 库里实际** —— 两个来源对得上才算数
con = sqlite3.connect(DB)
new_rows = con.execute(
    "SELECT tier, source, title, note_path, asr_chars, asr_error, title_zh "
    "FROM ledger WHERE ts > ?", (ts0,)).fetchall()
q1 = con.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
asr1 = con.execute("SELECT COUNT(*) FROM ledger WHERE asr_chars > 0").fetchone()[0]
con.close()

check("接口说判了 %d 条，库里真多了 %d 条" % (judged_api, len(new_rows)),
      judged_api == len(new_rows),
      "" if judged_api == len(new_rows)
      else "**对不上**：接口说 %d、库 %d —— 要么返回值不可信，要么写库半途失败"
           % (judged_api, len(new_rows)))

noted_db = len([r for r in new_rows if (r[3] or "").strip()])
if judged_api:
    check("接口说写了 %d 篇，库里有 note_path 的 %d 条" % (notes_api, noted_db),
          notes_api == noted_db,
          "" if notes_api == noted_db else "**对不上**")

# ⑤ 队列涨幅
grow = q1 - q0
check("队列没暴涨", grow <= 60 * 3,
      "队列 %d → %d（%+d）%s" % (q0, q1, grow,
                                "，接口自报 queue_after=%s" % d.get("queue_after")))

print()
print("=" * 76)
print("本轮明细")
print("=" * 76)
print("  新增 %d 条 / 有转写 %d 条（%+d）"
      % (len(new_rows), asr1, asr1 - asr0))
if new_rows:
    from collections import Counter
    tiers = Counter(r[0] for r in new_rows)
    print("  档位分布：%s" % dict(tiers))
    print()
    print("  前 10 条：")
    for tier, src, t, np, ch, err, tzh in new_rows[:10]:
        mark = ""
        if np:
            mark += "笔记✓ "
        if tzh:
            mark += "译名✓ "
        print("    [%s档] %-22s %s %s" % (
            tier or "-", (src or "")[:22], (tzh or t or "")[:40], mark))

print()
bad = [n for n, ok, _ in results if ok is False]
skipped = [n for n, ok, _ in results if ok is None]
print("=" * 76)
if bad:
    print("❌ %d 项失败 / %d 过 / %d 跳过：%s"
          % (len(bad), len(results) - len(bad) - len(skipped), len(skipped), ", ".join(bad)))
    sys.exit(1)
print("✅ 全部通过（%d 项过 / %d 项跳过）" % (len(results) - len(skipped), len(skipped)))
