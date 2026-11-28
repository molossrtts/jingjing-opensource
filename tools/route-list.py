"""路由清单快照：把 do_GET / do_POST 里所有 `if p == "..."` 的路径提取成 JSON。

为什么需要它（2026-11-25 拆 server.py 前）：
  - `api-snapshot.py` 只覆盖 GET 的真实响应，13 个 POST 一个都没覆盖
  - **POST 不能真调**（`/api/fetch` 空 body 会真的抓所有源、`/api/open` 会拉程序）
  - 但拆分最大的风险恰恰是「漏了一个路由」—— 静态提取路径集合就能抓这个

用法：
  python route-list.py --save    # 存基线
  python route-list.py --diff    # 和基线比
"""
import ast
import io
import os
import json
import sys

# 路径从 `_paths.py` 取（2026-11-27 为开源解耦；原来是硬编码的本机绝对路径）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths as P  # noqa: E402

SRC = os.path.join(P.tools_dir(), "patrol", "server.py")
BAK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "route-list.json")


def collect(path):
    src = io.open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    out = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name not in ("do_GET", "do_POST"):
            continue
        routes = []
        for sub in ast.walk(node):
            if not isinstance(sub, ast.If):
                continue
            t = sub.test
            if not (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name)
                    and t.left.id == "p" and t.comparators):
                continue
            c = t.comparators[0]
            if isinstance(c, ast.Constant) and isinstance(c.value, str):
                routes.append(c.value)
        out[node.name] = sorted(set(routes))
    return out


cur = collect(SRC)
total = sum(len(v) for v in cur.values())
print("当前路由：do_GET %d 个，do_POST %d 个（共 %d）"
      % (len(cur.get("do_GET", [])), len(cur.get("do_POST", [])), total))
for k in ("do_GET", "do_POST"):
    print()
    print("%s:" % k)
    for p in cur.get(k, []):
        print("  %s" % p)

if "--save" in sys.argv:
    io.open(BAK, "w", encoding="utf-8").write(
        json.dumps(cur, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    print()
    print("已存基线 → %s" % BAK)

if "--diff" in sys.argv:
    try:
        old = json.load(io.open(BAK, encoding="utf-8"))
    except Exception as e:
        print()
        print("读不到基线：%s" % e)
        sys.exit(1)
    print()
    print("=" * 70)
    print("和基线比对")
    print("=" * 70)
    bad = 0
    for k in ("do_GET", "do_POST"):
        a = set(old.get(k) or [])
        b = set(cur.get(k) or [])
        lost = a - b
        added = b - a
        if lost:
            bad += 1
            print("  ❌ %s 少了 %d 个：%s" % (k, len(lost), ", ".join(sorted(lost))))
        if added:
            print("  ⚠ %s 多了 %d 个：%s" % (k, len(added), ", ".join(sorted(added))))
        if not lost and not added:
            print("  ✓ %s 完全一致（%d 个）" % (k, len(a)))
    print()
    if bad:
        print("❌ 有路由丢失")
        sys.exit(1)
    print("✓ 路由集合未丢失")
