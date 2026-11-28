"""验证 /api/file 的四种情况（修正版）。

注意：`fallback_root` 现在指向 `D:\\Code\\src\\patrol-exe\\current\\notes`，
所以那个目录下的路径是**合法**的，文件不存在应报「文件不存在」（404）而不是 403。
"""
import json
import sqlite3
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7712"
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ask(path):
    url = BASE + "/api/file?" + urllib.parse.urlencode({"path": path})
    try:
        with op.open(url, timeout=15) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}
    except Exception as ex:
        return -1, {"error": str(ex)[:50]}


DB = r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tmp\patrol.db"
con = sqlite3.connect(DB)
real_note = con.execute(
    "SELECT note_path FROM ledger WHERE note_path != '' LIMIT 1").fetchone()[0]
old_root_note = con.execute(
    "SELECT note_path FROM ledger WHERE note_path LIKE '%patrol-exe%' LIMIT 1").fetchone()[0]
con.close()

CASES = [
    ("新目录的笔记", real_note, 200, ""),
    ("旧目录的笔记（fallback）", old_root_note, 200, ""),
    ("白名单内但文件没了",
     r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\notes\不存在的笔记xyz.md",
     404, "文件不存在"),
    ("旧目录内但文件没了",
     r"D:\Code\src\patrol-exe\current\notes\生活\20261123 测试不存在.md",
     404, "文件不存在"),
    ("完全不在白名单 + 文件存在", r"C:\Windows\win.ini", 403, "路径不在"),
    ("完全不在白名单 + 文件不存在",
     r"D:\某个不存在的地方\a.md", 404, "已经不在了"),
]

print("%-28s %-6s %-6s %s" % ("用例", "状态", "期望", "错误文案"))
print("-" * 96)
ok = 0
for label, path, want, kw in CASES:
    if not path:
        print("%-28s 跳过（库里没这种路径）" % label)
        continue
    code, d = ask(path)
    got = d.get("error") or ("OK" if d.get("ok") else "")
    good = (code == want) and (kw in got if kw else True)
    ok += 1 if good else 0
    print("%-28s %-6s %-6s %s %s"
          % (label, code, want, "✅" if good else "❌", (got or "")[:40]))
print()
print("通过 %d" % ok)
