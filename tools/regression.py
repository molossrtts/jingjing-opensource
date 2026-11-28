"""完整回归：把十几轮修的东西全部重验一遍。

这是「确认修复都还在」的检查，不是为了发现新问题。
跑法：所有用例一次性执行，汇总通过/失败。
"""
import os
import io
import json
import sqlite3
import subprocess
import sys

# 工具跟着项目走：脚本自己在哪，就用哪（2026-11-26 从 tmp\ 迁来时改的）
TMP = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

# ⚠️ **路径不再硬编码**（2026-11-27 为开源解耦）：
# 原来这下面三行都写着 `C:\Users\Administrator\Documents\deepseek-harness\...`，
# 换台机器直接跑不起来。现在统一从 `_paths.py` 取，它是三级定位
# （环境变量 PATROL_TOOLS → 已能 import 的 patrol → 本机兜底）。
sys.path.insert(0, TMP)
import _paths as P  # noqa: E402

DB = P.db_file()
# 内核源码真源（这几条静态检查要用它）
TOOLS = P.tools_dir()
P.make_importable()

results = []


def run_script(name, args=None):
    """跑一个验证脚本，看退出码。"""
    p = subprocess.run([PY, r"%s\%s" % (TMP, name)] + (args or []),
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    ok = p.returncode == 0
    out = (p.stdout or "").strip().splitlines()
    tail = out[-1] if out else ""
    results.append((name, ok, tail[:60]))
    return ok


def check(label, cond, detail=""):
    results.append((label, bool(cond), detail[:60]))


print("=" * 74)
print("完整回归")
print("=" * 74)

# ① 服务活着
try:
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open("http://127.0.0.1:7712/api/ping", timeout=10) as r:
        d = json.loads(r.read().decode())
    check("服务存活", d.get("ok") is True, "v%s" % d.get("version"))
except Exception as e:
    check("服务存活", False, str(e)[:40])

# ② 安全三道闸
run_script("verify-csrf.py")
run_script("verify-host.py")

# ③ 接口结构没退化
run_script("api-snapshot.py", ["--diff"])

# ④ 数据完整性
con = sqlite3.connect(DB)
n1 = con.execute(
    "SELECT COUNT(*) FROM ledger l WHERE NOT EXISTS (SELECT 1 FROM seen s WHERE s.key=l.key)"
).fetchone()[0]
check("ledger→seen 无漏记", n1 == 0, "%d 条" % n1)

n2 = con.execute(
    "SELECT COUNT(*) FROM queue q WHERE EXISTS (SELECT 1 FROM ledger l WHERE l.key=q.key)"
).fetchone()[0]
check("队列无已判过的", n2 == 0, "%d 条" % n2)

n3 = con.execute(
    "SELECT COUNT(*) FROM ledger WHERE source LIKE '%arXiv%' AND (url IS NULL OR url='')"
).fetchone()[0]
n3t = con.execute(
    "SELECT COUNT(*) FROM ledger WHERE source LIKE '%arXiv%'").fetchone()[0]
check("arXiv 补链进度", True, "%d/%d 已补" % (n3t - n3, n3t))

# ⑤ 死配置没回来
CFG = P.config_file()
d = json.load(io.open(CFG, encoding="utf-8"))
check("output.queue 没回来", "queue" not in (d.get("output") or {}))
check("write.need_confirm 没回来", "need_confirm" not in (d.get("write") or {}))

# ⑥ 关键配置值
check("asr.max_seconds == 35", (d.get("asr") or {}).get("max_seconds") == 35,
      str((d.get("asr") or {}).get("max_seconds")))

# ⑦ 前端 esc 加了单引号（静态查源码）
html = io.open(os.path.join(TOOLS, "patrol", "web", "index.html"),
               encoding="utf-8").read()
check("esc 转义单引号", "&#39;" in html)
check("start-patrol-serve.bat 存在",
      os.path.isfile(os.path.join(TOOLS, "start-patrol-serve.bat")))
con.close()

# ⑦ 「空数据/缺字段」这一类（Round 25）
print()
print("=== 空数据守卫 ===")
SRC = os.path.join(TOOLS, "patrol")

# bili._make_item 有 None 守卫
try:
    bili_src = io.open(SRC + r"\sources\bili.py", encoding="utf-8").read()
    check("bili._make_item 有空守卫", "return None" in bili_src
          and "not bvid and not title" in bili_src)
except Exception as e:
    check("bili._make_item 有空守卫", False, str(e)[:30])

# 三处模型 JSON 的字段顺序
try:
    j_src = io.open(SRC + r"\judge.py", encoding="utf-8").read()
    # judge 的 prompt 里 title_zh 必须在 tier 之前
    import re as _re
    m = _re.search(r'\{"title_zh".*?"tier"', j_src, _re.S)
    check("judge: title_zh 在第一", bool(m))
    # distill 的 check 必须在 title 之前
    m2 = _re.search(r'"evergreen":\s*true,\s*\n\s*"check"', j_src)
    check("distill: check 在第二位", bool(m2), "找到" if m2 else "顺序变了")
except Exception as e:
    check("模型 JSON 字段顺序", False, str(e)[:30])

# 四个解析器都有守卫
try:
    import os as _os
    SROOT = SRC + r"\sources"
    guards = {}
    for fn, pat in (("api.py", "if not title"), ("html.py", "if not url"),
                    ("rss.py", "if not title"), ("bili.py", "not bvid and not title")):
        try:
            t = io.open(_os.path.join(SROOT, fn), encoding="utf-8").read()
            guards[fn] = pat in t
        except Exception:
            guards[fn] = False
    check("四个解析器都有空守卫", all(guards.values()),
          "缺: " + ",".join(k for k, v in guards.items() if not v) if not all(guards.values()) else "4/4")
except Exception as e:
    check("四个解析器都有空守卫", False, str(e)[:30])

# 前端 tier / title_zh 空值兜底
try:
    h = io.open(SRC + r"\web\index.html", encoding="utf-8").read()
    check("前端 tier 空值显示「—」", 'it.tier ? String(it.tier) : "—"' in h)
    check("前端 title_zh 空值只显原文", 'String(it.title_zh || "").trim()' in h)
except Exception as e:
    check("前端空值兜底", False, str(e)[:30])

# ⑧ 跨天重置 + 编码（Round 4 of 同类问题）
print()
print("=== 时间与编码 ===")
try:
    a_src = io.open(SRC + r"\auto_loop.py", encoding="utf-8").read()
    w_src = io.open(SRC + r"\write.py", encoding="utf-8").read()
    check("auto 跨天重置", 'st.get("date") != today' in a_src)
    check("write 跨天重置", 'st.get("date") != today' in w_src)
except Exception as e:
    check("跨天重置", False, str(e)[:30])

# 文件写操作必须有 encoding —— **用 ast 找真正的 open 调用**，不靠文本匹配
# （文本匹配会把 docstring 里的 `open(p, "w")` 当成真代码，2026-11-25 误报过一次）
try:
    import ast as _ast
    miss = []
    for fn in os.listdir(SRC):
        if not fn.endswith(".py"):
            continue
        src = io.open(os.path.join(SRC, fn), encoding="utf-8").read()
        tree = _ast.parse(src)
        lines = src.split("\n")
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            f = node.func
            if not (isinstance(f, _ast.Name) and f.id == "open"):
                continue
            seg = lines[node.lineno - 1]
            # 只关心「写」模式
            mode = ""
            if len(node.args) >= 2 and isinstance(node.args[1], _ast.Constant):
                mode = str(node.args[1].value)
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, _ast.Constant):
                    mode = str(kw.value.value)
            if "w" not in mode or "b" in mode:
                continue
            enc = any(kw.arg == "encoding" for kw in node.keywords)
            if not enc:
                miss.append("%s:%d" % (fn, node.lineno))
    check("文件写都指定 encoding", not miss,
          "缺: " + ",".join(miss[:3]) if miss else "全部指定")
except Exception as e:
    check("文件写都指定 encoding", False, str(e)[:40])

# ⑨ url_fallback（Round 9 of 同类问题）
try:
    api_src = io.open(SRC + r"\sources\api.py", encoding="utf-8").read()
    check("api.py 支持 url_fallback", "f_url_fallback" in api_src
          and "url_fallback" in api_src)
    _c = json.load(io.open(
        P.config_file(),
        encoding="utf-8"))
    hn = None
    for x in (_c.get("sources") or []):
        if "Hacker" in (x.get("name") or ""):
            hn = x
            break
    ok_fb = bool(hn and (hn.get("fields") or {}).get("url_fallback"))
    check("HN 配了 url_fallback", ok_fb,
          (hn.get("fields") or {}).get("url_fallback", "")[:44] if ok_fb else "未配置")
except Exception as e:
    check("url_fallback", False, str(e)[:40])

# ⑩ note_path 不能指向不存在的文件（Round 10 of 同类问题）
# 2026-11-29 扩展：**顺便查 0 字节 / 过短**。
# 只看「文件在不在」不够 —— 写到一半崩了、或者 `_try_write` 打开了却什么都没写，
# 文件是「在」的，但内容是空的，用户点开一片白。
try:
    import sqlite3 as _sq
    _con = _sq.connect(DB)
    _rows = _con.execute(
        "SELECT note_path, tier FROM ledger WHERE note_path != ''").fetchall()
    _con.close()
    _miss = [p for (p, _t) in _rows if not os.path.isfile(p)]
    # 空文件（0 字节）和「极短」（<120 字节，连 frontmatter 都放不下）
    _zero, _tiny = [], []
    for (p, _t) in _rows:
        try:
            _sz = os.path.getsize(p)
        except Exception:
            continue
        if _sz == 0:
            _zero.append(p)
        elif _sz < 120:
            _tiny.append((p, _sz))
    check("笔记路径都真实存在", not _miss,
          "缺 %d 条（共 %d）" % (len(_miss), len(_rows)) if _miss
          else "%d 条全在" % len(_rows))
    check("没有空笔记文件", not _zero and not _tiny,
          "0 字节 %d 个 / <120 字节 %d 个" % (len(_zero), len(_tiny))
          if (_zero or _tiny) else "%d 条都非空" % len(_rows))
except Exception as e:
    check("笔记路径都真实存在", False, str(e)[:40])

# ⑪ `last_title_zh` 只允许在 judge() 里清空（Round 9 的 bug 防回退）
# 起因：`distill()` 开头写着 `self.last_title_zh = ""`，理由是「避免串台」——
# 但它根本不用这个字段。而 judge_pending 的流程是
#   judge() → 写笔记 → **distill()** → record()
# 于是「写笔记时有值、记账时被清空」→ 笔记中文标题、账本 title_zh 空。
# 这条检查用 AST 看那行赋值到底在哪个函数里 —— 用 grep 会把注释和别的函数算进来。
try:
    import ast as _ast
    _jp = os.path.join(TOOLS, "patrol", "judge.py")
    _tree = _ast.parse(io.open(_jp, encoding="utf-8").read())
    _owners = []          # 哪些函数里有 `self.last_title_zh = ""`
    for _node in _ast.walk(_tree):
        if not isinstance(_node, _ast.FunctionDef):
            continue
        for _sub in _ast.walk(_node):
            # self.last_title_zh = ""  →  Assign(targets=[Attribute(attr='last_title_zh')])
            if isinstance(_sub, _ast.Assign):
                for _t in _sub.targets:
                    if (isinstance(_t, _ast.Attribute)
                            and _t.attr == "last_title_zh"):
                        _val = _sub.value
                        _is_empty = (isinstance(_val, _ast.Constant)
                                     and _val.value == "")
                        if _is_empty:
                            _owners.append(_node.name)
    # 只该在 judge() 里出现
    _bad_owners = [f for f in _owners if f != "judge"]
    check("last_title_zh 只在 judge() 里清空",
          not _bad_owners,
          ("出现在：" + ", ".join(sorted(set(_bad_owners)))) if _bad_owners
          else "只在 judge() 里（%d 处）" % len(_owners))
except Exception as e:
    check("last_title_zh 只在 judge() 里清空", False, str(e)[:40])

# ⑫ judge_pending 用的是局部变量，不是 j.last_title_zh（同一 bug 的另一半）
try:
    _pipe = io.open(os.path.join(TOOLS, "patrol", "pipeline.py"),
                    encoding="utf-8").read()
    # 允许出现一次（就是取出来那一行），但不能两处都用它
    _uses = _pipe.count('getattr(j, "last_title_zh"')
    check("pipeline 用局部变量存译名", _uses <= 1,
          "出现 %d 次（应 ≤1：只留取出来那一行）" % _uses)
except Exception as e:
    check("pipeline 用局部变量存译名", False, str(e)[:40])

# ⑬ **功能级**：`store.record()` 真的能写进账本（2026-11-29 加）
#
# 为什么加这条：上一轮我用脚本改 store.py 时，`s.find('pass', j)` 范围没限制，
# **把 `record()` 里整个 `INSERT INTO ledger ... commit()` 块（18 行）删了**。
# 而当时的 26 项检查**全是文本匹配和数据一致性**（数现有库里的行、查配置字段），
# **没有一条会真的调一次 `record()`** —— 所以它绿油油地放过了这次删代码。
#
# 这条检查的做法：建一个**临时库**，真调一次 `record()`，断言账本多了 1 条。
# 几十毫秒，不碰真库。
try:
    sys.path.insert(0, TOOLS)
    import shutil as _sh
    import tempfile as _tf
    from patrol.store import Store as _Store
    from patrol.sources.base import Item as _Item

    _td = _tf.mkdtemp(prefix="regress-record-")
    try:
        _db = os.path.join(_td, "t.db")
        _st = _Store(_db)
        _st.record(_Item(source="回归自检", title="record 能写账本",
                         url="https://example.com/regress-record", summary="内容"),
                   2, "回归用", note_path=r"D:\x\r.md", cluster="技术工具",
                   run="20261129-000000", summary="摘要")
        _con = sqlite3.connect(_db)
        _n = _con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        _row = _con.execute("SELECT title, tier, note_path FROM ledger").fetchone()
        _con.close()
        _st.close()
        check("record() 能写进账本", _n == 1 and _row and _row[0], 
              "临时库写进 %d 条" % _n if _n else "❌ 一条都没写进去（INSERT 块可能被删）")
    finally:
        _sh.rmtree(_td, ignore_errors=True)
except Exception as e:
    check("record() 能写进账本", False, str(e)[:50])

# ⑭ **功能级**：`_note_mode` 的语义没被改坏
# （上一条能抓「写不进库」，这一条抓「该不该写的判断」）
try:
    from patrol import config as _C
    from patrol.notes import _note_mode as _nm
    _c = _C._normalize(_C._merge(_C.DEFAULTS, {
        "output": {"note_mode": {"1": "skip", "2": "detail", "3": "detail"}}}))
    _r = (_nm(_c, 1), _nm(_c, 2), _nm(_c, 3))
    check("note_mode 三档语义", _r == ("", "detail", "detail"),
          "1/2/3 档 = %r" % (_r,))
except Exception as e:
    check("note_mode 三档语义", False, str(e)[:50])

# ⑮ **功能级**：`_write_note()` 真的能写出文件（2026-11-29 加）
#
# 上一条抓「账本写不进」，这条抓「笔记文件写不出」——
# 两者是数据落盘的两个出口，坏一个用户都会看不到东西。
# 上一轮刚发现 `_write_note` 失败时返回空串、调用方 `if np:` 没 else，**完全静默**。
try:
    import shutil as _sh2
    import tempfile as _tf2
    from patrol import config as _C2
    from patrol.notes import _write_note as _wn
    from patrol.sources.base import Item as _It2

    _td2 = _tf2.mkdtemp(prefix="regress-note-")
    try:
        _cfg2 = _C2._normalize(_C2._merge(_C2.DEFAULTS, {
            "output": {"notes_root": _td2, "fallback_root": "",
                       "note_mode": {"1": "skip", "2": "detail", "3": "detail"}},
        }))
        _p2 = _wn(_cfg2, _It2(source="回归自检", title="写笔记能落盘",
                              url="https://example.com/regress-note", summary="内容"),
                  2, "回归用", "技术工具")
        _ok2 = bool(_p2) and os.path.isfile(_p2) and os.path.getsize(_p2) > 0
        check("_write_note() 能落盘", _ok2,
              ("写出 %d 字节" % os.path.getsize(_p2)) if _ok2 else "❌ 返回空或文件不存在")
    finally:
        _sh2.rmtree(_td2, ignore_errors=True)
except Exception as e:
    check("_write_note() 能落盘", False, str(e)[:50])

# ⑯ **功能级**：去重真的生效（`mark_seen` + `is_seen` 成对）
# 去重坏了不会报错，只会「同一条内容被反复抓、反复判、反复写笔记」——
# 表现是队列莫名变大 + 笔记库出现重复文件。
try:
    _td3 = _tf2.mkdtemp(prefix="regress-seen-")
    try:
        _st3 = _Store(os.path.join(_td3, "t.db"))
        _k = "u:regress-dedup-20261129"
        _before = _st3.is_seen(_k)
        _st3.mark_seen(_k, "回归自检", "去重测试", 2)
        _after = _st3.is_seen(_k)
        _st3.mark_seen(_k, "回归自检", "去重测试", 2)      # 重复写一次
        _c3 = sqlite3.connect(os.path.join(_td3, "t.db"))
        _n3 = _c3.execute("SELECT COUNT(*) FROM seen WHERE key=?", (_k,)).fetchone()[0]
        _c3.close()
        _st3.close()
        check("去重生效（mark_seen/is_seen）",
              _before is False and _after is True and _n3 == 1,
              "写前=%s 写后=%s 重复写后 %d 条" % (_before, _after, _n3))
    finally:
        _sh2.rmtree(_td3, ignore_errors=True)
except Exception as e:
    check("去重生效（mark_seen/is_seen）", False, str(e)[:50])

# ⑰ **功能级**：队列上限真的会挤掉最旧的（2026-11-29 加）
#
# `push(max_queue=N)` 超了就删最旧的 —— 这条链坏了不会报错，
# 只会让队列无限涨，然后 `_trim` 那处异常被 `_db_error` 吞掉（同位置只报一次）。
# 所以必须功能级验一次。
try:
    _td4 = _tf2.mkdtemp(prefix="regress-trim-")
    try:
        _st4 = _Store(os.path.join(_td4, "t.db"))
        _pushed = 0
        for _i in range(10):
            _it4 = _It2(source="回归自检", title="队列上限测试 %d" % _i,
                        url="https://example.com/trim-%d" % _i, summary="x")
            if _st4.push(_it4, max_queue=5):
                _pushed += 1
        _c4 = sqlite3.connect(os.path.join(_td4, "t.db"))
        _q4 = _c4.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
        _c4.close()
        _st4.close()
        # 10 条都进了（pushed=10），但队列被压到 5
        check("队列上限会挤掉最旧的", _pushed == 10 and _q4 == 5,
              "push 进 %d 条 / 队列剩 %d 条（应 5）" % (_pushed, _q4))
    finally:
        _sh2.rmtree(_td4, ignore_errors=True)
except Exception as e:
    check("队列上限会挤掉最旧的", False, str(e)[:50])

# ⑱ **配置归一化必须幂等**（2026-11-29 加）
# `save()` 写 `_merge(DEFAULTS, user)`，`load()` 又 `_normalize` 它。
# 不幂等 = 每轮存读都会漂一点，最后配置变成什么样没人说得清。
try:
    import copy as _copy

    _a = _C2._normalize(_C2._merge(_C2.DEFAULTS, {}))
    _b = _C2._normalize(_copy.deepcopy(_a))
    _cases2 = [
        ("空", {}),
        ("字符串数字", {"judge": {"max_tokens": "400", "timeout": "60"}}),
        ("零", {"fetch": {"retries": 0, "cooldown_hours": 0}}),
        ("空串", {"output": {"notes_root": "", "fallback_root": ""}}),
    ]
    _bad2 = []
    for _lbl, _u in _cases2:
        _x = _C2._normalize(_C2._merge(_C2.DEFAULTS, _copy.deepcopy(_u)))
        _y = _C2._normalize(_copy.deepcopy(_x))
        if _x != _y:
            _bad2.append(_lbl)
    check("配置归一化幂等", (_a == _b) and not _bad2,
          "不幂等的用例: %s" % _bad2 if _bad2 else "4 个用例 + 默认配置都幂等")
except Exception as e:
    check("配置归一化幂等", False, str(e)[:50])

# ⑲ **功能级**：方向池真的在轮转（2026-11-29 加）
#
# 这个 bug 修过两次：第一次是 `pool.sort` 只按 weight + 稳定排序 → 每轮同一批；
# 第二次是「上次跑过没有」查了 `ledger`（只记判过档的）而不是 `source_runs`。
# 两次都是**不会报错**的形态，只能靠功能级验证。
try:
    from patrol.fetch import _resolve_directions as _rd

    _pool = [
        {"name": "甲", "keywords": ["ka"], "level": "main", "weight": 1},
        {"name": "乙", "keywords": ["kb"], "level": "main", "weight": 1},
        {"name": "丙", "keywords": ["kc"], "level": "main", "weight": 1},
    ]
    _cfgd = _C2._normalize(_C2._merge(_C2.DEFAULTS, {
        "fetch": {"direction_pool": _pool, "auto_dirs_pool": True,
                  "auto_dirs_max": 2, "directions": []},
    }))
    _first = [nm for nm, _ in _rd(_cfgd, {})]
    # 「甲」刚跑过 → 下一轮不该再选它（它该排到最后）
    _second = [nm for nm, _ in _rd(_cfgd, {"甲": int(__import__("time").time())})]
    _rotates = ("甲" in _first) and ("甲" not in _second)
    check("方向池会轮转", _rotates,
          "第一轮 %s → 甲跑过后第二轮 %s" % (_first, _second))
except Exception as e:
    check("方向池会轮转", False, str(e)[:50])

# ⑳ **纯函数**：`translate()` 必须先判语言（2026-11-29 加）
#
# 实测过的 bug：给中文摘要喂 `translate()`，模型**反向翻成英文** ——
# 笔记里 `## 摘要` 是英文、`<details>` 里反倒是中文原文，完全颠倒。
# 这里只测 `_looks_chinese`（纯函数，不调 API、不花钱），
# 它坏掉 = 那个「中文被翻成英文」会回来。
try:
    from patrol.judge import _looks_chinese as _lc

    _cn = "前阵子发现爱奇艺、网易云这些会员「首年便宜、第二年悄悄涨价 + 自动续费」，各家价格口径又不一样"
    _en = ("Scalpel and Brush: Pruning and Targeted Weight Editing of Large Language "
           "Models. We show that removing a small number of attention heads reduces "
           "refusal rates by 34% while preserving benchmark accuracy.")
    _mixed = "用 Node + GitHub Actions 做了个零数据库的会员比价小站，托管在 Vercel，约 400 页静态页"
    _r = (_lc(_cn), _lc(_en), _lc(_mixed), _lc(""))
    # 注意：单个汉字 `_lc("短")` 返回 True 是**对的**（它就是中文），不测它 ——
    # 第一版我把期望写成 False，检查红了，红的是我的期望不是代码。
    check("translate 先判语言", _r == (True, False, True, False),
          "中=%s 英=%s 中英混=%s 空=%s" % _r)
except Exception as e:
    check("translate 先判语言", False, str(e)[:50])

# ㉑ **功能级**：重判时 `ts` 必须保留（2026-11-29 加）
#
# 原来 `record` 用 `INSERT OR REPLACE`，主键 `key` 撞了整行替换 —— **包括 `ts`**。
# 于是同一条被判第二次时，它「从昨天跑到今天」：
# 11-25 的日报写「判了 419 条」，账本复算只有 415 条，差的就是这么移走的。
# 重判的成因是 `dequeue` 失败（那条留在队列里，下一轮又被判一次）。
try:
    _td5 = _tf2.mkdtemp(prefix="regress-ts-")
    try:
        _st5 = _Store(os.path.join(_td5, "t.db"))
        _it5 = _It2(source="回归自检", title="重判保 ts",
                    url="https://example.com/ts-regress", summary="x")
        _st5.record(_it5, 2, "第一次")
        _c5 = sqlite3.connect(os.path.join(_td5, "t.db"))
        _ts1 = _c5.execute("SELECT ts FROM ledger WHERE key=?", (_it5.key,)).fetchone()[0]
        _c5.close()
        _st5.record(_it5, 3, "第二次")          # 模拟重判（同 key）
        _c5 = sqlite3.connect(os.path.join(_td5, "t.db"))
        _ts2, _tier2, _n5 = _c5.execute(
            "SELECT ts, tier, (SELECT COUNT(*) FROM ledger) FROM ledger WHERE key=?",
            (_it5.key,)).fetchone()
        _c5.close()
        _st5.close()
        check("重判保留原 ts", _ts1 == _ts2 and _tier2 == 3 and _n5 == 1,
              "ts %s / tier→%s / 条数 %d" % (
                  "没变" if _ts1 == _ts2 else "❌被改了", _tier2, _n5))
    finally:
        _sh2.rmtree(_td5, ignore_errors=True)
except Exception as e:
    check("重判保留原 ts", False, str(e)[:50])

# ㉒ **功能级**：`pending()` 排除账本里已有的 key（2026-11-29 加）
#
# 重判的根因就在这：判完 `record()` 成功、`dequeue()` 失败 → 那条留在队列 →
# 下一轮 `pending()` 又把它取走 → 再判一次（白花钱 + ts 被挪走）。
# 这条检查**故意不 dequeue**，看 `pending()` 会不会把它滤掉。
try:
    _td6 = _tf2.mkdtemp(prefix="regress-pending-")
    try:
        _st6 = _Store(os.path.join(_td6, "t.db"))
        _a6 = _It2(source="回归自检", title="A已判过", url="https://example.com/pa", summary="x")
        _b6 = _It2(source="回归自检", title="B待判", url="https://example.com/pb", summary="y")
        for _x in (_a6, _b6):
            _st6.push(_x)
        _st6.record(_a6, 2, "已判")        # 写账本，但**不 dequeue**
        _pend = [p["title"] for p in _st6.pending(10)]
        _st6.close()
        check("pending 排除已判过的", _pend == ["B待判"],
              "返回 %s（应只有 B待判）" % (_pend,))
    finally:
        _sh2.rmtree(_td6, ignore_errors=True)
except Exception as e:
    check("pending 排除已判过的", False, str(e)[:50])

# ㉓ **契约级**：MCP `patrol_sources` 必须带上「这源会不会跑」的字段（2026-11-29 加）
#
# 原来只给 name/type/quota/enabled，于是 AI 看到「V2EX quota=10」会以为它每轮抓 10 条，
# 实际 `min_interval_minutes=1440`（一天才跑一次）；连续失败 25 次的源看起来也和正常源一样。
# AI 拿这份结果判断「这个源能不能用」会被误导。
try:
    from patrol import mcp as _mcp

    _r23 = _mcp._call("patrol_sources", {})
    _src23 = (_r23.get("sources") or [])
    _need = {"min_interval_minutes", "fail_streak", "ok_rate", "last_fail", "auto_disabled"}
    _missing = []
    for _s in _src23:
        _lack = _need - set(_s.keys())
        if _lack:
            _missing.append((_s.get("name"), sorted(_lack)))
    _has_note = bool(_r23.get("note"))
    check("MCP sources 字段齐全",
          (not _missing) and _has_note and len(_src23) > 0,
          ("%d 个源都带齐 5 个健康字段" % len(_src23)) if not _missing
          else "缺字段: %s" % _missing[:2])
except Exception as e:
    check("MCP sources 字段齐全", False, str(e)[:50])

# ㉔ **契约级**：MCP `patrol_stats` 要给「汇总」而不只是几十条明细（2026-11-29 加）
#
# 原来的返回只有 `queue / days / by_source_tier`，而 `by_source_tier` 是
# 「源 × 档位」的长列表（实测 57 条）。AI 读它找「最近几天大概怎么样」很费劲。
# 补了 `totals`（判了多少 / 各档多少 / 几个源）和 `top_sources`（产出率最高的 8 个）。
try:
    _r24 = _mcp._call("patrol_stats", {"days": 3})
    _tot = _r24.get("totals") or {}
    _top = _r24.get("top_sources") or []
    _ok24 = (
        isinstance(_tot.get("judged"), int)
        and isinstance(_tot.get("by_tier"), dict)
        and isinstance(_tot.get("sources"), int)
        and isinstance(_top, list) and len(_top) <= 8
        # 明细仍然在（要按源×档位查的时候用）
        and isinstance(_r24.get("by_source_tier"), list)
        and isinstance(_r24.get("queue"), int)
    )
    check("MCP stats 有汇总", _ok24,
          "判 %s 条 / %s / %s 个源 / top %d 条" % (
              _tot.get("judged"), _tot.get("by_tier"),
              _tot.get("sources"), len(_top)))
except Exception as e:
    check("MCP stats 有汇总", False, str(e)[:50])

# ㉕ **契约级**：MCP `patrol_fetch` 要能「只抓临时源」（2026-11-29 加）
#
# 原来 `keyword`/`up_mid` 只是「额外加一个临时源」，其它 19 个常规源照样跑 ——
# 实测 `patrol_fetch(keyword="Obsidian 笔记")` 加了 **48 条**，其中只有 8 条是那个词，
# 耗时和流量都白花。补了 `only_adhoc` 参数后**只跑 1 个源、加 4 条**。
#
# 这里只做**静态契约检查**（真调会抓取，几十秒 + 写队列，不适合放回归）。
try:
    import io as _io25
    _src25 = _io25.open(os.path.join(TOOLS, "patrol", "mcp.py"), encoding="utf-8").read()
    _has_param = '"only_adhoc"' in _src25
    _used = 'args.get("only_adhoc")' in _src25
    _has_scan = '"scanned"' in _src25
    check("MCP fetch 支持只抓临时源", _has_param and _used and _has_scan,
          "schema=%s 用上了=%s 返回scanned=%s" % (_has_param, _used, _has_scan))
except Exception as e:
    check("MCP fetch 支持只抓临时源", False, str(e)[:50])

# 汇总
print()
print("%-32s %-6s %s" % ("检查项", "结果", "备注"))
print("-" * 74)
bad = 0
for name, ok, detail in results:
    if not ok:
        bad += 1
    print("%-32s %-6s %s" % (name, "✅" if ok else "❌", detail))

print()
print("=" * 74)
if bad:
    print("❌ %d 项失败 / 共 %d 项" % (bad, len(results)))
    sys.exit(1)
print("✅ %d 项全部通过" % len(results))
