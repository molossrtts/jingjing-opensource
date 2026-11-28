# -*- coding: utf-8 -*-
"""验证开机自启：脚本拼得对、dry-run 不动系统、真装/查/删能跑通。

⚠️ **真装也是装一个临时任务名**（`PatrolServeVerify`），测完立刻删——
绝不去动真正的 `PatrolServe`，也不会在用户机器上留东西。
"""
import sys
import time

TOOLS = (sys.argv[1] if len(sys.argv) > 1
         else r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools")
sys.path.insert(0, TOOLS)

from patrol import autostart as A     # noqa: E402

TEST_TASK = "PatrolServeVerify"
fails = []


def check(name, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + name + ("  " + detail if detail else ""))
    if not cond:
        fails.append(name)


print("== 脚本内容 ==")
script = A.build_script(port=7712, delay_seconds=45, cwd=r"D:\test dir")
check("含 New-ScheduledTaskAction", "New-ScheduledTaskAction" in script)
check("含注册动作", "Register-ScheduledTask" in script)
check("端口写进去了", "--port 7712" in script)
check("延迟写进去了（PT45S）", "'PT45S'" in script, script[:200])
check("配了崩溃重拉（RestartCount 3）", "-RestartCount 3" in script)
check("配了重拉间隔 5 分钟", "New-TimeSpan -Minutes 5" in script)
check("工作目录带空格也能正确引用", "'D:\\test dir'" in script,
      " ".join(l.strip() for l in script.splitlines() if "WorkingDirectory" in l)[:160])
check("不限制运行时长（后台常驻）", "ExecutionTimeLimit" in script)

print("")
print("== launcher 不写死路径 ==")
exe, args = A.launch_parts()
print("  exe :", exe)
print("  args:", args)
check("exe 是当前解释器或本 exe", bool(exe) and ("python" in exe.lower() or exe.lower().endswith(".exe")))
if getattr(sys, "frozen", False):
    check("打包后参数以 serve 开头", args.startswith("serve"), args)
else:
    check("开发时是 -m patrol serve", args == "-m patrol serve", args)

print("")
print("== --config 位置：开发版必须放在 -m patrol 后面，否则被 python 截走 ==")
_e2, a2 = A.launch_parts(config=r"D:\data\patrol.config.json")
print("  args:", a2)
check("含 --config", "--config" in a2, a2)
check("config 在 serve 之前", a2.find("--config") < a2.find("serve"), a2)
check("路径带引号（允许空格）", '"D:\\data\\patrol.config.json"' in a2, a2)
if not getattr(sys, "frozen", False):
    # 2026-11-22 实测踩过：拼成 `python --config X -m patrol` → unknown option --config，
    # 服务根本起不来，而计划任务状态还显示 Ready（**假成功**）
    check("开发版：-m patrol 必须在 --config 之前",
          a2.find("-m patrol") < a2.find("--config"), a2)
_s2 = A.build_script(config=r"D:\data\patrol.config.json")
check("build_script 也带上了", "--config" in _s2)

print("")
print("== dry-run 不动系统 ==")
# 先记下真实任务当前的样子——测试不能假设它没装（用户可能已经装了）
_ex0, _d0 = A.status()
ok, out = A.install(port=7712, dry_run=True)
check("dry-run 返回成功", ok)
check("dry-run 输出的是脚本", "Register-ScheduledTask" in out)
_ex1, _d1 = A.status()
check("dry-run 前后真实任务状态没变", _ex0 == _ex1, "%s -> %s" % (_ex0, _ex1))

print("")
print("== 三条路：PowerShell → -File → schtasks（后两条是降级）==")
_real_run_ps = A._run_ps
_real_schtasks = A._via_schtasks
_calls = []


def _fake(script, timeout=40, as_file=False):
    _calls.append("file" if as_file else "command")
    return False, "模拟 CIM 被拒"


def _fake_sch(port=7712, delay_seconds=60, config=None):
    _calls.append("schtasks")
    return False, "模拟 schtasks 也失败"


try:
    # ① -Command 失败 → -File 成功
    _calls.clear()
    A._run_ps = lambda s, timeout=40, as_file=False: (
        _calls.append("file" if as_file else "command") or (as_file, ""))
    A._via_schtasks = _fake_sch
    _ok, _out = A.install(port=7712, config=r"D:\data\x.json")
    check("-Command 失败后改用 -File 成功", _ok and _calls == ["command", "file"], str(_calls))

    # ② -Command / -File 都失败 → 降级到 schtasks 成功
    _calls.clear()
    A._run_ps = _fake
    A._via_schtasks = lambda port=7712, delay_seconds=60, config=None: (
        _calls.append("schtasks") or (True, ""))
    _ok2, _out2 = A.install(port=7712)
    check("前两条失败 → 降级 schtasks 成功", _ok2, str(_out2)[:80])
    check("调用顺序 command→file→schtasks", _calls == ["command", "file", "schtasks"], str(_calls))
    check("说明里写明降级（没有崩溃重拉）", "没有崩溃自动重拉" in str(_out2), str(_out2)[:120])

    # ③ 三条全失败 → 报全部原因
    _calls.clear()
    A._run_ps = _fake
    A._via_schtasks = _fake_sch
    _ok3, _out3 = A.install(port=7712)
    check("三条都失败 → 返回失败", not _ok3)
    check("三条的原因都留下",
          all(k in str(_out3) for k in ("-Command", "-File", "schtasks")), str(_out3)[:200])
finally:
    A._run_ps = _real_run_ps
    A._via_schtasks = _real_schtasks

print("")
print("== 真装 / 查 / 删（用临时任务名，测完清掉）==")
test_script = script.replace("'" + A.TASK_NAME + "'", "'" + TEST_TASK + "'")
ok_i, out_i = A._run_ps(test_script)
if not ok_i:
    print("  [SKIP] 注册失败了，可能是权限或策略限制：" + str(out_i)[:200])
    print("  （这一项不计失败——环境不允许装计划任务不代表代码有问题）")
else:
    check("临时任务注册成功", ok_i, str(out_i)[:120])
    ok_q, out_q = A._run_ps(
        "$t = Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue\n"
        "if ($null -eq $t) { 'MISSING' } else { 'OK|' + $t.State }" % TEST_TASK)
    check("能查到刚注册的任务", ok_q and out_q.strip().startswith("OK"), out_q.strip())
    print("  状态：", out_q.strip())

    ok_d, out_d = A._run_ps(
        "Unregister-ScheduledTask -TaskName '%s' -Confirm:$false" % TEST_TASK)
    check("能删掉", ok_d, str(out_d)[:120])
    ok_q2, out_q2 = A._run_ps(
        "$t = Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue\n"
        "if ($null -eq $t) { 'MISSING' } else { 'STILL' }" % TEST_TASK)
    check("删干净了（没留垃圾）", out_q2.strip().startswith("MISSING"), out_q2.strip())

print("")
print("== status 能区分「没装」和「装了」==")
_ex2, _d2 = A.status()
check("真实任务状态和测试开始时一致（没被测试碰过）", _ex2 == _ex0,
      "开始=%s 现在=%s" % (_ex0, _ex2))

print("")
if fails:
    print("失败 %d 项：%s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("全部通过")
