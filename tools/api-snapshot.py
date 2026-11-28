"""接口行为快照：记录每个接口的「结构签名」，供重构前后对比。

用途：想重构 `do_GET` / `do_POST` 那 634 行时，先跑这个存一份，
重构后再跑一遍，diff 为空才说明行为没变。

**只记录结构和少量稳定的值，不记录会变的内容**（时间戳、计数、UUID 之类）：
  - 顶层 key 集合
  - 每个 key 的类型
  - 列表类字段的「元素 key 集合」
  - 状态码

用法：
  python api-snapshot.py --save     # 存一份基线到 api-snapshot.json
  python api-snapshot.py --diff     # 和基线对比，打印差异
"""
import json
import os
import sys
import urllib.error
import urllib.request

op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = "http://127.0.0.1:7712"
SNAP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "api-snapshot.json")

GETS = [
    "/api/ping", "/api/diag", "/api/autostart", "/api/report",
    "/api/stats?days=7", "/api/sources", "/api/source-templates",
    "/api/progress", "/api/items?limit=5", "/api/models",
    "/api/capabilities", "/api/config",
]


def shape(v, depth=0):
    """把一个值压缩成「结构描述」，丢掉会变的内容。"""
    if isinstance(v, dict):
        # ⚠️ **动态 key 的 dict**（2026-11-26 第三次踩）：
        # `/api/sources` 的 `run_stats` 是 `{源名: {runs, fails, ...}}` ——
        # 源名会随配置变（加源 / 删源 / 方向池升降 / 自动停用），
        # 把它当固定字段记，快照就会因为「源列表变了」而误报。
        # 判据：**key 里含非 ASCII 就当成动态名字**（配置字段名都是英文）。
        if v and not all(k.isascii() for k in v.keys()):
            keys = set()
            for x in v.values():
                if isinstance(x, dict):
                    keys |= set(x.keys())
            return {"__dynkey_dict_keys__": sorted(keys)}
        if depth >= 2:                      # 太深就只记 key 数
            return {"__dict_keys__": sorted(v.keys())}
        return {k: shape(x, depth + 1) for k, x in sorted(v.items())}
    if isinstance(v, list):
        if not v:
            return ["<empty>"]
        # ⚠️ **取所有元素的 key 并集**，不是只看第一个（2026-11-25 踩）：
        # `/api/items` 的列表里混着 ledger 条目（16 个字段）和 queue 条目（5 个字段），
        # 首元素是哪一类取决于当次状态 —— 只记首元素会**随机误报**。
        # 并集稳定：字段集合不变时，顺序和比例怎么变都不影响比对。
        if all(isinstance(x, dict) for x in v):
            keys = set()
            for x in v:
                keys |= set(x.keys())
            # ⚠️ **只记 key 并集，不记元素样本**（2026-11-25 又踩）：
            # `__sample__` 依赖「这次返回了哪些项」——`/api/items` 可能全是 queue（5 字段）
            # 也可能混着 ledger（16 字段），样本里的字段会时有时无。
            # 并集是稳定的：只要字段集合不变，怎么混都不影响。
            return {"__list_dict_keys__": sorted(keys),
                    "__elem_count__": "any"}
        return [shape(v[0], depth + 1)]
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    return type(v).__name__


def fetch(path):
    try:
        with op.open(BASE + path, timeout=30) as r:
            code = r.status
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code = e.code
        raw = e.read().decode("utf-8", "replace")
    except Exception as e:
        return {"__error__": type(e).__name__}
    try:
        d = json.loads(raw)
    except Exception:
        return {"__code__": code, "__non_json__": True, "__len__": len(raw)}
    return {"__code__": code, "shape": shape(d)}


def take():
    out = {}
    for p in GETS:
        out[p] = fetch(p)
    return out


mode = sys.argv[1] if len(sys.argv) > 1 else "--diff"
cur = take()

if mode == "--save":
    with open(SNAP, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2, sort_keys=True)
    print("已存基线: %s（%d 个接口）" % (SNAP, len(cur)))
elif mode == "--diff":
    if not os.path.exists(SNAP):
        print("没有基线，先跑 --save")
        sys.exit(0)
    with open(SNAP, encoding="utf-8") as f:
        base = json.load(f)
    diffs = []
    for p in GETS:
        a = base.get(p)
        b = cur.get(p)
        if a is None:
            diffs.append("新增接口: %s" % p)
        elif a == b:
            continue
        else:
            # 找出具体差在哪
            def walk(x, y, path=""):
                if type(x) != type(y):
                    diffs.append("%s%s 类型变: %s → %s"
                                 % (p, path, type(x).__name__, type(y).__name__))
                    return
                if isinstance(x, dict):
                    for k in set(x) | set(y):
                        if k not in x:
                            diffs.append("%s%s.%s 新增" % (p, path, k))
                        elif k not in y:
                            diffs.append("%s%s.%s 消失" % (p, path, k))
                        else:
                            walk(x[k], y[k], path + "." + k)
                elif isinstance(x, list):
                    if len(x) != len(y):
                        diffs.append("%s%s 列表长度 %d → %d" % (p, path, len(x), len(y)))
                    elif x and y:
                        walk(x[0], y[0], path + "[0]")
                elif x != y:
                    diffs.append("%s%s: %r → %r" % (p, path, x, y))
            walk(a, b)
    if diffs:
        print("发现 %d 处差异：" % len(diffs))
        for d in diffs[:40]:
            print("  " + d)
        sys.exit(1)
    print("✓ 和基线完全一致（%d 个接口）" % len(cur))
