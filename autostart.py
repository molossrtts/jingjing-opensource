# -*- coding: utf-8 -*-
"""开机自启 + 崩溃恢复 —— 用 Windows 计划任务记住「怎么把本软件拉起来」。

**为什么要它**：`auto` 自动跑是写在 serve 进程里的循环。
进程不在，抓取、判档、写笔记、日报全都不发生——而没人会天天记得手动双击。
「不用会话提醒」的前提，是**开机就有人把它拉起来**。

**三条设计约束**：

1. **只在用户显式执行 `patrol autostart install` 时才动系统**。
   装启动项是改用户机器环境，不能在 auto / serve 里偷偷做。

2. **跑的是「当前这份安装」**——打包后是 `Patrol.exe`，开发时是 `python -m patrol`。
   用 `sys.frozen` 判断，**不写死路径**（写死的话换台机器就指向不存在的文件）。

3. **失败要能自己恢复**：计划任务配 `RestartCount=3 / RestartInterval=5min`，
   进程崩了系统会重拉。不配这个，崩一次就等于没装。

⚠️ **和「单实例检测」的关系**：serve 自带端口占用检测（第二个实例会自己退出），
所以「计划任务拉起 + 用户又手动点开」不会双开——多出来的那个会退。
"""
import io
import os
import subprocess
import tempfile
import sys

TASK_NAME = "PatrolServe"


def launch_parts(config=None):
    """拼出「怎么把本软件重新拉起来」→ `(可执行文件, 参数)`。

    **不写死路径**：路径由「现在跑的是什么」推出来。
    打包后 `sys.frozen` 为真，可执行文件就是 exe 自己；否则是当前解释器 + `-m patrol`。

    `config` 给了就把 `--config <路径>` 塞进去——**这是让 exe 和开发版共用同一份配置的唯一办法**。
    不给的话，exe 会在**自己所在目录**找 `patrol.config.json`，而那个目录每次重新打包都会被清掉，
    用户配的数据（源、key、笔记库路径）就跟着没了。

    ⚠️ **位置不一样，两种启动方式不同**：
    - 打包后：`Patrol.exe --config X serve` —— `--config` 是 patrol 自己的全局参数，放哪都行
    - 开发时：`python -m patrol --config X serve` —— **必须放在 `-m patrol` 之后**，
      放前面会被 python 解释器截走（报 `unknown option --config`，服务根本起不来）
    """
    cfg_part = ""
    if config:
        cfg_part = ' --config "%s"' % str(config)
    if getattr(sys, "frozen", False):
        return sys.executable, (cfg_part + " serve").strip()
    return sys.executable, ("-m patrol" + cfg_part + " serve").strip()


def _ps_quote(s):
    """PowerShell 单引号字符串：里面的单引号要写两遍。"""
    return "'" + str(s).replace("'", "''") + "'"


def build_script(port=7712, delay_seconds=60, cwd=None, config=None):
    """生成注册计划任务的 PowerShell 脚本。

    单独拆出来是为了能**打印给人看**（`--dry-run`）——改系统之前先看清要执行什么。
    """
    exe, args = launch_parts(config=config)
    port_part = " --port %d" % int(port)
    # ⚠️ `--ensure` 是 **launcher（Patrol.exe）才有的参数**，`python -m patrol` 不认识它
    # （argparse 会直接报 `unrecognized arguments: --ensure`，服务起不来 —— 2026-11-22 实测踩到）。
    # 所以只有 frozen（真 exe）时才追加；开发模式下没有 launcher 这层，只能退回裸 `serve`
    # （代价：那种装法没有自愈——但开发模式本来就靠人手动开）。
    if getattr(sys, "frozen", False):
        args = (args + port_part + " --ensure").strip()
    else:
        args = (args + port_part).strip()
    cwd = cwd or os.getcwd()

    # **套一层 .bat**（2026-11-26 加）：
    # 原来计划任务直接跑 `python -m patrol serve`，于是 **stdout/stderr 全部丢弃** ——
    # 服务哪天静默退出，日志里一个字都查不到（2026-11-25 就这么踩过：
    # 状态从 Running 变 Ready，不知道什么原因）。
    #
    # bat 做四件事：重定向到 `logs\patrol-serve.log`、记退出码、**无条件 `exit /b 1`**、
    # 设 `PYTHONIOENCODING=utf-8`。
    # 为什么必须非零退出：`RestartCount` **只对非零退出生效**，常驻服务正常退出时
    # 返回码往往是 0，任务会认为「跑完了」，不会重启。
    #
    # 三个 bat 的坑（都踩过）：必须 **CRLF**（LF 会被 cmd 拒绝执行，LastTaskResult 255）；
    # **不能写中文注释**（GBK 下变乱码命令，同样 255）；文件名和提示语保持 ASCII。
    bat_path = os.path.join(cwd, "start-patrol-serve.bat")
    bat_lines = [
        "@echo off",
        "setlocal",
        "set PYTHONIOENCODING=utf-8",
        # `%~dp0` = 这个 bat 自己所在目录。比写死绝对路径通用——bat 和
        # `patrol.config.json` 本来就在同一个目录里。
        "cd /d %~dp0",
        "if not exist logs mkdir logs",
        # **locale 无关的时间戳**（2026-11-27）：`%DATE% %TIME%` 跟控制台区域走，
        # 中文系统上日志会写成 `[2026/11/27 ???? 20:53:28.91]`，时间不可读。
        # 多一次 powershell.exe 调用（~0.5 秒），换一个能读的日志。
        "\"%SYSTEMROOT%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" "
        "-NoProfile -Command \"Get-Date -Format 'yyyy-MM-dd HH:mm:ss'\" "
        "> \"%TEMP%\\patrol-now.txt\"",
        "set /p NOW=<\"%TEMP%\\patrol-now.txt\"",
        "del \"%TEMP%\\patrol-now.txt\" >nul 2>&1",
        # 启动横幅：日志里能看出「这次是什么时候起的」。11-25 服务静默退出时，
        # 只有「退出」那一行、没有「启动」，很难判断它到底起没起过。
        "echo.>> logs\\patrol-serve.log",
        "echo [%NOW%] starting>> logs\\patrol-serve.log",
        '"%s" %s >> logs\\patrol-serve.log 2>&1' % (exe, args),
        # 先存到变量再记：直接写 `%ERRORLEVEL%` 在 echo 里会被重定向符号前的空格影响
        "set RC=%ERRORLEVEL%",
        # 退出时间再取一次（服务可能跑了几小时/几天）
        "\"%SYSTEMROOT%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" "
        "-NoProfile -Command \"Get-Date -Format 'yyyy-MM-dd HH:mm:ss'\" "
        "> \"%TEMP%\\patrol-now.txt\"",
        "set /p NOW=<\"%TEMP%\\patrol-now.txt\"",
        "del \"%TEMP%\\patrol-now.txt\" >nul 2>&1",
        "echo [%NOW%] exited with code %RC%>> logs\\patrol-serve.log",
        # **无条件非零**：`RestartCount` 只对非零退出生效，常驻服务正常退出时
        # 返回码往往是 0，任务会认为「跑完了」，不会重启。
        "exit /b 1",
    ]
    bat_text = "\r\n".join(bat_lines) + "\r\n"

    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        # ⚠️ **先比对，再写文件**（2026-11-26 调整顺序）：
        # 原来把 `Set-Content` 放在比对之前，于是「重装自启」即使判定为
        # 「任务已一致、跳过」，**bat 文件还是被覆盖了**。
        # 虽然核心逻辑一样，但用户手改过的 bat（加了自己的日志路径之类）
        # 会被无声还原。跳过就应该是**真的什么都不动**。
        "$batPath = %s" % _ps_quote(bat_path),
        # ⚠️ **别一上来就 -Force**（2026-11-22 用户要求）：
        # `Register-ScheduledTask -Force` 会**先停掉运行中的任务实例**，
        # 于是「重装自启」= 「把正在跑的服务杀掉」。用户点一次那个 bat，
        # 服务就没了，表现是「双击图标打不开」，排查了三轮才发现是这个。
        # 现在：任务已存在且「可执行文件」指向同一个 bat → 什么都不做，直接退出。
        "$old = Get-ScheduledTask -TaskName %s -ErrorAction SilentlyContinue" % _ps_quote(TASK_NAME),
        "if ($old -and $old.Actions.Count -gt 0"
        " -and $old.Actions[0].Execute -eq $batPath) {",
        "  Write-Host '任务已存在且指向同一个 bat，跳过（什么都不改）'",
        "  exit 0",
        "}",
        # 确实要装（或要更新）时才写 bat。
        # 用 here-string + Set-Content -Encoding ascii：bat 必须纯 ASCII，
        # 否则中文注释会被 GBK 拆成乱码命令（LastTaskResult 255）。
        "$batText = @'",
        bat_text.rstrip("\r\n"),
        "'@",
        "Set-Content -Path $batPath -Value $batText -Encoding ascii",
        # **action 指向 bat**，不再直接跑 python —— 那一层就是日志
        "$act = New-ScheduledTaskAction -Execute %s -WorkingDirectory %s"
        % (_ps_quote(bat_path), _ps_quote(cwd)),
        "$trg = New-ScheduledTaskTrigger -AtLogOn",
        # 登录后等一会儿再起：网络/代理往往还没就绪，起太早第一轮必然全失败
        "$trg.Delay = 'PT%dS'" % max(0, int(delay_seconds)),
        # 第二个触发器：每 5 分钟自愈一次。
        "$trg2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1)"
        " -RepetitionInterval (New-TimeSpan -Minutes 5)",
        "$set = New-ScheduledTaskSettingsSet -RestartCount 3"
        " -RestartInterval (New-TimeSpan -Minutes 5)"
        " -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries"
        " -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero)"
        " -MultipleInstances IgnoreNew",
        # ⚠️ **必须以最高权限运行**（2026-11-22 踩）：
        # 被普通 shell 拉起的 Patrol.exe 拿不到写权限——写笔记库、写日报全 PermissionError。
        # 走计划任务 + RunLevel Highest 之后才有完整管理员权限。
        "$prn = New-ScheduledTaskPrincipal -UserId \"$env:USERDOMAIN\\$env:USERNAME\""
        " -LogonType Interactive -RunLevel Highest",
        "Register-ScheduledTask -TaskName %s -Action $act -Trigger $trg,$trg2"
        " -Settings $set -Principal $prn -Force | Out-Null" % _ps_quote(TASK_NAME),
    ])


def _run_ps(script, timeout=40, as_file=False):
    """跑一段 PowerShell，返回 (ok, 输出)。**失败不抛异常**——调用方要能报原因。

    `as_file=True` 时把脚本当**文件路径**用 `-File` 执行，而不是 `-Command` 传字符串。
    见 `install()` 里的降级说明。
    """
    try:
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
        cmd += (["-File", script] if as_file else ["-Command", script])
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout)
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        return p.returncode == 0, out
    except Exception as e:
        return False, repr(e)


def _run_ps_file(script_text, timeout=60):
    """把脚本写成临时 .ps1 再用 `-File` 执行。

    **为什么要这一步**：PyInstaller 打的 exe 用 `-Command` 调 `New-ScheduledTaskAction`
    会报「拒绝访问」（CIM 层），但**同一段脚本存成文件用 `-File` 跑就成功**
    （2026-11-22 实测，python 版用 `-Command` 也能成，只有 exe 这样）。
    根因没查清，但这条路稳，所以做成自动降级而不是让人记命令。
    """
    fd, p = tempfile.mkstemp(prefix="patrol-autostart-", suffix=".ps1")
    os.close(fd)
    try:
        # BOM：脚本里有中文路径时不带 BOM 会被 PowerShell 5.1 按 GBK 解
        with io.open(p, "w", encoding="utf-8-sig") as f:
            f.write(script_text)
        return _run_ps(p, timeout=timeout, as_file=True)
    finally:
        try:
            os.remove(p)
        except Exception:
            pass


def install(port=7712, delay_seconds=60, cwd=None, dry_run=False, config=None):
    """注册计划任务。`dry_run=True` 只返回将要执行的脚本，不碰系统。

    `config` 见 `launch_parts()`——**exe 一定要传它**，否则配置会落在 exe 目录、重新打包就没了。

    **自动降级**：PyInstaller 的 exe 用 `-Command` 调 CIM 会被拒（「拒绝访问」），
    这时自动改走「写临时 .ps1 + `-File` 执行」。人不用记两条命令。
    """
    script = build_script(port=port, delay_seconds=delay_seconds, cwd=cwd, config=config)
    if dry_run:
        return True, script
    # 路径 1（首选）：PowerShell —— 能设「崩溃自动重拉」
    ok, out = _run_ps(script)
    if ok:
        return ok, out or ("已注册计划任务 %s" % TASK_NAME)
    # 路径 2：同一段脚本存成文件再执行（有些环境 `-Command` 传长字符串会出问题）
    ok2, out2 = _run_ps_file(script)
    if ok2:
        return True, "(已注册计划任务 %s；-Command 那次失败，改用脚本文件执行成功)" % TASK_NAME
    # 路径 3（降级）：schtasks —— 装得上，但**没有崩溃自动重拉**
    ok3, out3 = _via_schtasks(port=port, delay_seconds=delay_seconds, config=config)
    if ok3:
        return True, ("已注册计划任务 %s（降级：用 schtasks 装的，**没有崩溃自动重拉**）"
                      % TASK_NAME)
    # 三条都失败：多半是 PyInstaller 的 exe 拿不到建计划任务的权限。
    # 把脚本包成桌面的 .bat ——**双击一次就行**，人不用记命令行。
    bat, berr = _write_helper_bat(script, config=config)
    tail = ("\n\n三条路都没成功（多半是 exe 拿不到建计划任务的权限）。\n"
            "已经给你准备好一个一键文件：\n  %s\n"
            "**双击它**，跑完就装好了。" % bat) if bat else ("\n\n自动准备一键文件也失败了：%s" % berr)
    return False, ("① -Command：%s\n② -File：%s\n③ schtasks：%s%s"
                   % (str(out)[:200], str(out2)[:200], str(out3)[:200], tail))


def _via_schtasks(port=7712, delay_seconds=60, config=None):
    """用 `schtasks.exe` 建任务——**绕开 PowerShell 的 CIM 层**。

    为什么要有这条路：PyInstaller 打的 exe 用 `-Command` 和 `-File` 调
    `New-ScheduledTaskAction` **都被拒**（`HRESULT 0x80041003 拒绝访问`），
    而同一台机器上手写 PowerShell、python 版都成功（2026-11-22 实测，根因没查清）。
    `schtasks` 走的是另一个 API，exe 下能成。

    **代价**：`schtasks` 设不了「崩溃自动重拉」（那是 `New-ScheduledTaskSettingsSet`
    才有的）。所以这条路是**降级**：开机自启有，崩溃恢复没有。
    """
    exe, args = launch_parts(config=config)
    args = (args + " --port %d" % int(port)).strip()
    tr = '"%s" %s' % (exe, args)
    mins = max(1, int(delay_seconds) // 60)      # /delay 格式是 MMMM:SS，最小 1 分钟
    cmd = ["schtasks", "/create", "/tn", TASK_NAME, "/tr", tr,
           "/sc", "onlogon", "/delay", "%04d:00" % mins,
           "/rl", "highest",                      # 最高权限：否则写不进笔记库（见 build_script 注释）
           "/f"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=40)
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        return p.returncode == 0, out
    except Exception as e:
        return False, repr(e)


def _write_helper_bat(script_text, config=None):
    """把注册脚本包成桌面的一个 `.bat`，返回路径。

    **为什么需要**：PyInstaller 的 exe 启动的子进程建不了计划任务
    （`Access is denied`，CIM 和 schtasks 都被拒，根因没查清），
    但**同一段脚本由 Explorer 双击启动就成**。所以让软件把这一步准备好，
    人只需要双击一次——不用记命令行。

    ⚠️ `.bat` 必须存 **ANSI**（`mbcs`）：存 UTF-8 的话 cmd 按 GBK 解，中文全是乱码。
    """
    ps1 = os.path.join(tempfile.gettempdir(), "patrol-autostart.ps1")
    try:
        with io.open(ps1, "w", encoding="utf-8-sig") as f:
            f.write(script_text)
    except Exception as e:
        return "", "写 ps1 失败：%r" % e

    # 落点：**不再放桌面**（2026-11-22 用户要求）。
    # 为什么改：那个 bat 的内容是 `Register-ScheduledTask ... -Force`，
    # 而 `-Force` 会**先停掉运行中的任务实例**——用户一点它，正在跑的服务就被杀了，
    # 表现是"双击图标打不开"，排查了三轮才发现。
    # 放在 exe 旁边（current\），需要装自启时按提示路径去找，不会被误点。
    cands = [os.path.dirname(sys.executable or "") or os.getcwd(),
             tempfile.gettempdir()]
    desk = ""
    for cand in cands:
        if cand and os.path.isdir(cand):
            try:
                probe = os.path.join(cand, ".patrol-write-probe")
                with io.open(probe, "w", encoding="utf-8") as f:
                    f.write("x")
                os.remove(probe)
                desk = cand
                break
            except Exception:
                continue          # 写不了就换下一个
    if not desk:
        return "", "没有可写的目录（exe 目录和 TEMP 都写不了）"

    bat = os.path.join(desk, "装千里目自启.bat")
    body = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "echo 正在注册千里目开机自启...\r\n"
        'powershell -NoProfile -ExecutionPolicy Bypass -File "' + ps1 + '"\r\n'
        "if errorlevel 1 (\r\n"
        "  echo.\r\n"
        "  echo [失败] 往上翻看原因；可以把这个窗口截图发我。\r\n"
        ") else (\r\n"
        "  echo.\r\n"
        "  echo [完成] 千里目会在每次登录后自动启动。\r\n"
        ")\r\n"
        "echo.\r\n"
        "pause\r\n"
    )
    try:
        with io.open(bat, "w", encoding="mbcs", errors="replace") as f:
            f.write(body)
        return bat, ""
    except Exception as e:
        return "", "写 bat 失败：%r" % e


def uninstall():
    ok, out = _run_ps(
        "$ErrorActionPreference = 'Stop'\n"
        "Unregister-ScheduledTask -TaskName %s -Confirm:$false" % _ps_quote(TASK_NAME))
    return ok, out or ("已删除计划任务 %s" % TASK_NAME if ok else "删除失败")


def status():
    """查计划任务在不在、什么状态。返回 `(exists, 描述)`。"""
    ok, out = _run_ps(
        "$t = Get-ScheduledTask -TaskName %s -ErrorAction SilentlyContinue\n"
        "if ($null -eq $t) { 'MISSING' } else {\n"
        "  $i = Get-ScheduledTaskInfo -TaskName %s\n"
        "  'OK|' + $t.State + '|' + $i.LastRunTime + '|' + $i.LastTaskResult\n"
        "}" % (_ps_quote(TASK_NAME), _ps_quote(TASK_NAME)))
    if not ok:
        return False, out
    if out.strip().startswith("MISSING"):
        return False, "未安装（跑 `patrol autostart install` 装上）"
    parts = out.strip().split("|")
    if len(parts) >= 4:
        state, last, code = parts[1], parts[2], parts[3]
        return True, "已安装 · 状态=%s · 上次运行=%s · 结果码=%s%s" % (
            state, last, code, _explain_code(state, code))
    return True, out.strip()


# 计划任务的 LastTaskResult 常见值（2026-11-26 实测确认）
_CODE_NOTES = {
    "0": "（上次正常退出）",
    "267009": "（正在运行）",
    # ⚠️ 这个最容易被误读成故障：它表示「新实例被拒绝」，
    #    而原因通常是 **MultipleInstances=IgnoreNew + 已经有一个实例在跑** —— 完全正常。
    #    实测：服务在跑（ping 通）、手动 schtasks /run 之后结果码依然是它。
    "2147946720": "（忽略：已有实例在跑，新实例被 IgnoreNew 拒绝）",
    "267011": "（还没跑过）",
    "255": "（任务启动失败，多半是 .bat 写坏了——检查 CRLF 和是否混进了中文）",
}


def _explain_code(state, code):
    """把 LastTaskResult 翻成人话。**不认识的码不要瞎猜**，留空让人去查。"""
    c = str(code).strip()
    note = _CODE_NOTES.get(c)
    if note:
        return note
    # 拒绝/权限类：只在「没在运行」时才值得警惕
    if c.startswith("214794") and str(state).lower() != "running":
        return "（非零，且任务没在运行——查命令路径和权限）"
    return ""

