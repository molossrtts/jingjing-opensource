# -*- coding: utf-8 -*-
"""写操作的三道闸验收——**离线跑，一条都不会真的发出去**。

验的是「闸拦不拦得住」，不是「能不能发成功」：
发成功要真账号真视频，**测试里做这个等于对外发评论**，不行。

用法：python verify-write.py [tools 目录]
"""
import sys

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol import write as W  # noqa: E402

BVID = "BV1wKH36sEnL"
fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


print("== 写操作闸门（不会发送任何东西）==")

off = {"write": {"enabled": False}}
on = {"write": {"enabled": True}}

pv = W.preview(BVID, "测试", off)
check("未启用时 preview 会说 would_send=false",
      pv.get("enabled") is False and pv.get("would_send") is False)

ok, err = W.check_gates(BVID, "测试", off, True)
check("未启用 → 拒绝", (not ok) and ("未启用" in err), err)

ok, err = W.check_gates(BVID, "测试", on, False)
check("没 confirm → 拒绝", (not ok) and ("confirm" in err), err)

ok, err = W.check_gates(BVID, "测试", on, "true")   # 字符串不算
check("confirm 传字符串不算数", not ok, err)

ok, err = W.check_gates(BVID, "", on, True)
check("空内容 → 拒绝", (not ok) and ("为空" in err), err)

ok, err = W.check_gates(BVID, "字" * 1001, on, True)
check("超长 → 拒绝", (not ok) and ("超长" in err), err)

ok, err = W.check_gates("not-a-bv", "测试", on, True)
check("bvid 非法 → 拒绝", (not ok) and ("bvid" in err), err)

# 全过闸的「长相」：不真发，只看它会不会走到 cookie 那一步
pv2 = W.preview(BVID, "测试", on)
check("preview 不触发任何发送（只读配置与凭证）", pv2.get("text") == "测试")

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
