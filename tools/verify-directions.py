# -*- coding: utf-8 -*-
"""验证 `_resolve_directions`：手选 + 池子补充的合成规则。

这条是「方向池升降级」和「实际抓什么」之间的连接件——
它错了，池子算得再准也不会影响抓取。
"""
import sys

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol.pipeline import _resolve_directions   # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


def base_cfg(**over):
    fc = {
        "directions": ["缺氧"],
        "auto_dirs_pool": True,
        "auto_dirs_max": 3,
        "auto_dirs_keywords_per": 1,
        "direction_pool": [
            {"name": "心理", "keywords": ["彭凯平", "卡尼曼 噪音"], "level": "main", "weight": 2},
            {"name": "技术工具", "keywords": ["DSH 插件"], "level": "main", "weight": 2},
            {"name": "医学健康", "keywords": ["科普 辟谣"], "level": "main", "weight": 1},
            {"name": "写作", "keywords": ["视频脚本"], "level": "main", "weight": 1},
            {"name": "军事政策", "keywords": ["战例 复盘"], "level": "observe", "weight": 1},
            {"name": "职场管理", "keywords": ["管理"], "level": "observe", "weight": 1},
            {"name": "旧方向", "keywords": ["旧"], "level": "main", "weight": 1, "retired": True},
        ],
    }
    fc.update(over)
    return {"fetch": fc}


print("== 默认：手选 + 池子按 weight 补 ==")
d = _resolve_directions(base_cfg())
names = [n for n, _k in d]
kws = dict(d)
print("  结果:", d)
check("手选的方向在最前", names[0] == "缺氧")
check("权重高的先补", names[1:3] == ["心理", "技术工具"], str(names))
check("补到上限就停（3 个）", len(names) == 4, "实际 %d 个：%s" % (len(names), names))
check("观察池不参与", "军事政策" not in names and "职场管理" not in names)
check("已停用不参与", "旧方向" not in names)
check("搜索词用 keywords 而不是名字", kws.get("心理") == "彭凯平", str(kws.get("心理")))

print("")
print("== 关掉自动补 ==")
d2 = _resolve_directions(base_cfg(auto_dirs_pool=False))
check("只剩手选的", [n for n, _ in d2] == ["缺氧"], str(d2))

print("")
print("== 上限 0 = 不补 ==")
d3 = _resolve_directions(base_cfg(auto_dirs_max=0))
check("只剩手选的", [n for n, _ in d3] == ["缺氧"], str(d3))

print("")
print("== 手选和池子重名不重复 ==")
cfg = base_cfg(directions=["心理"])
d4 = _resolve_directions(cfg)
check("重名只出现一次", [n for n, _ in d4].count("心理") == 1, str(d4))

print("")
print("== 池里没有 main 方向时只是手选 ==")
cfg = base_cfg(direction_pool=[
    {"name": "A", "keywords": ["a"], "level": "observe"},
    {"name": "B", "keywords": ["b"], "level": "main", "retired": True},
])
d5 = _resolve_directions(cfg)
check("没有可补的就只有手选", [n for n, _ in d5] == ["缺氧"], str(d5))

print("")
print("== 每方向关键词数可调 ==")
d6 = _resolve_directions(base_cfg(auto_dirs_max=1, auto_dirs_keywords_per=2))
got = [k for n, k in d6 if n == "心理"]
check("一个方向取到 2 个搜索词", got == ["彭凯平", "卡尼曼 噪音"], str(got))

print("")
print("== 空配置不崩 ==")
try:
    d7 = _resolve_directions({})
    check("空 cfg → 空列表", d7 == [], str(d7))
except Exception as e:
    check("空 cfg → 空列表", False, "抛了：" + repr(e)[:80])

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
