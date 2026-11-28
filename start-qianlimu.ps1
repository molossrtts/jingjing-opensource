# 千里目启动器（由 .lnk 通过 powershell.exe 调用）
# 为什么是 .ps1 而不是 .cmd：
#   .cmd 会被 SmartScreen 拦（实测：提示里写着「文件类型: .cmd」）。
#   .ps1 是纯文本，SmartScreen 不拦；而 powershell.exe 本身有签名。
#
# 这件事做三件：
#   ① 服务在跑 -> 直接开界面（~1 秒）
#   ② 没在跑   -> schtasks 拉起（任务计划服务建进程，不走 ShellExecute）
#   ③ 等 ping  -> 通了才开，避免浏览器先弹出来再报「无法访问」

$ErrorActionPreference = 'SilentlyContinue'
$port  = 7712
$task  = 'PatrolServe'
$url   = "http://127.0.0.1:$port/"
$chrome = 'C:\Program Files\Google\Chrome\Application\chrome.exe'

function Test-Alive {
    try {
        Invoke-WebRequest -Uri ($url + 'api/ping') -UseBasicParsing -TimeoutSec 2 | Out-Null
        return $true
    } catch { return $false }
}

function Open-UI {
    if (Test-Path $chrome) {
        Start-Process -FilePath $chrome -ArgumentList @(
            "--app=$url", '--window-size=1600,1000', '--window-position=160,40'
        ) | Out-Null
    } else {
        Start-Process $url | Out-Null
    }
}

if (-not (Test-Alive)) {
    # 服务没在跑：让任务计划去拉（不碰 exe，因此不触发 SmartScreen）
    & schtasks.exe /run /tn $task 2>$null | Out-Null
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 700
        if (Test-Alive) { break }
    }
}

if (Test-Alive) {
    Open-UI
} else {
    # 起不来就说清楚，别静默
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show(
        "服务没能起来（30 秒内 7712 不通）。`n`n排查：`n  schtasks /query /tn PatrolServe /v /fo LIST",
        "千里目") | Out-Null
}
