# -*- coding: utf-8 -*-
"""验证永久笔记：解析规则（纯逻辑，不调模型）+ 落盘格式 + 不重复写。"""
import io
import os
import shutil
import sys
import tempfile

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol.judge import _parse_evergreen              # noqa: E402
from patrol.pipeline import _write_evergreen          # noqa: E402
from patrol.sources import Item                        # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


print("== 解析：合格 ==")
ok_obj = {"evergreen": True, "title": "降级到 X 之前先看 X 的第一行",
          "idea": "回退路径本身也会失败，先花三秒确认目标可用，避免从坏的退到更坏的。",
          "check": "下次要回退到某个分支时，先看它最近一次提交能不能跑。",
          "links": ["回滚", "降级", "验证"]}
d = _parse_evergreen(ok_obj)
check("判定合格", d.get("ok") is True, str(d))
check("title 保留", d.get("title") == ok_obj["title"])
check("hard check 保留", "回退" in d.get("check", ""))
check("links 全留（3 个）", len(d.get("links") or []) == 3, str(d.get("links")))

print("")
print("== 解析：各种不合格 ==")
check("evergreen=false → 不合格",
      _parse_evergreen({"evergreen": False, "why": "只是资讯"}).get("ok") is False)
check("evergreen=false 带出 why",
      "资讯" in _parse_evergreen({"evergreen": False, "why": "只是资讯"}).get("why", ""))
check("缺 check → 不合格（复述）",
      _parse_evergreen({"evergreen": True, "title": "t", "idea": "i"}).get("ok") is False)
check("缺 title → 不合格",
      _parse_evergreen({"evergreen": True, "idea": "i", "check": "c"}).get("ok") is False)
check("缺 idea → 不合格",
      _parse_evergreen({"evergreen": True, "title": "t", "check": "c"}).get("ok") is False)
check("空对象不崩", _parse_evergreen({}).get("ok") is False)
check("None 不崩", _parse_evergreen(None).get("ok") is False)
check("字符串不崩", _parse_evergreen("oops").get("ok") is False)
check("links 不是数组也不崩",
      _parse_evergreen({"evergreen": True, "title": "t", "idea": "i",
                        "check": "c", "links": "notalist"}).get("ok") is True)
check("links 超 3 个截断",
      len(_parse_evergreen({"evergreen": True, "title": "t", "idea": "i",
                            "check": "c", "links": ["a", "b", "c", "d", "e"]})["links"]) == 3)

print("")
work = tempfile.mkdtemp(prefix="patrol-eg-")
notes = os.path.join(work, "notes")
item = Item(title="原始标题", url="https://example.com/x", source="S", summary="摘要")

print("== 落盘 ==")
cfg = {"output": {"notes_root": notes}}
p = _write_evergreen(cfg, item, 3, "why", "技术工具", d)
check("生成了文件", bool(p) and os.path.exists(p), str(p))
if p:
    check("落在 _永久笔记 下", "_永久笔记" in p, p)
    body = io.open(p, encoding="utf-8").read()
    check("有 frontmatter", body.startswith("---\n") and "type: evergreen" in body)
    check("有日期", "created: " in body)
    check("有簇", "cluster: 技术工具" in body)
    check("有一级标题", ("# " + ok_obj["title"]) in body)
    check("有想法正文", "回退路径本身也会失败" in body)
    check("有硬检验小节", "## 硬检验" in body)
    check("硬检验内容在", "先看它最近一次提交能不能跑" in body)
    check("双链写法 [[..]]", "[[回滚]]" in body, body[-200:])
    check("记了来源", "https://example.com/x" in body)

print("")
print("== 不重复写 ==")
p2 = _write_evergreen(cfg, item, 3, "why", "技术工具", d)
check("同名第二次返回空", p2 == "", str(p2))
files = [f for f in os.listdir(os.path.join(notes, "_永久笔记")) if f.endswith(".md")]
check("目录里只有 1 个文件", len(files) == 1, str(files))

print("")
print("== 该不写的时候就不写 ==")
check("没配 notes_root → 不写",
      _write_evergreen({"output": {}}, item, 3, "", "", d) == "")
check("d 不合格 → 不写",
      _write_evergreen(cfg, item, 3, "", "", {"ok": False, "why": "x"}) == "")
check("d 为 None → 不写", _write_evergreen(cfg, item, 3, "", "", None) == "")
check("title 空 → 不写",
      _write_evergreen(cfg, item, 3, "", "", {"ok": True, "title": "", "idea": "i"}) == "")

print("")
print("== 默认关（要额外花钱，不能默认开）==")
from patrol import config as C     # noqa: E402
check("evergreen 默认 False", C.DEFAULTS["output"].get("evergreen") is False)
check("evergreen_min_tier 默认 3", C.DEFAULTS["output"].get("evergreen_min_tier") == 3)

shutil.rmtree(work, ignore_errors=True)

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
