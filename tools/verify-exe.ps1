# verify-exe.ps1 —— patrol exe 一键验收
#
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\verify-exe.ps1                 # 全量（含真实抓取）
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\verify-exe.ps1 -SkipFetch      # 跳过联网抓取
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\verify-exe.ps1 -KeepTestDir    # 跑完不删测试目录（排查用）
#
# 退出码：0 = 全过（**且 0 跳过**），1 = 有失败或有跳过
#
# ⚠️ 汇总里的「跳过」不计入「通过」。带跳过的全绿不等于验收完成——那只是没测。
#
# 覆盖：8 条主验收 + 单实例检测 + 「拷走再测」（WorkingDirectory 故意设 C:\Windows）
# 设计原则：**不要求人手动点**，一条命令出结果；失败时按口诀给出归属提示。

param(
    [string]$DistPath = "D:\Code\src\patrol-exe\dist\Patrol",
    [string]$TestDir  = "D:\tmp\patrol-test",
    [int]$Port        = 0,           # 0 = 自动挑一个空闲端口。别写死：7712/7799 都被本机常驻服务占着
    [switch]$SkipFetch,
    [switch]$KeepTestDir,
    [string]$ResultFile = ""     # 非空 = 额外写一份 JSON 结果，给 release.ps1 这类上层脚本读
)

$ErrorActionPreference = "Continue"
$script:results = New-Object System.Collections.ArrayList
$script:proc = $null

function Add-Result([string]$name, [bool]$ok, [string]$detail, [string]$hint = "", [switch]$Skip) {
    [void]$script:results.Add([pscustomobject]@{
        Item = $name; Pass = [bool]$ok; Detail = $detail; Hint = $hint; Skipped = [bool]$Skip
    })
    if ($Skip) {
        Write-Host ("  [SKIP] {0}  {1}" -f $name, $detail) -ForegroundColor DarkGray
        return
    }
    $mark = if ($ok) { "PASS" } else { "FAIL" }
    Write-Host ("  [{0}] {1}  {2}" -f $mark, $name, $detail)
}

function Get-Api([string]$path, [int]$timeout = 5) {
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:$Port$path" -UseBasicParsing -TimeoutSec $timeout
        return [pscustomobject]@{
            Status = $r.StatusCode
            Text   = [Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
        }
    } catch { return $null }
}

function Post-Api([string]$path, $obj, [int]$timeout = 70) {
    try {
        $body = [Text.Encoding]::UTF8.GetBytes(($obj | ConvertTo-Json -Depth 8 -Compress))
        $r = Invoke-WebRequest "http://127.0.0.1:$Port$path" -Method POST -Body $body `
            -ContentType "application/json" -UseBasicParsing -TimeoutSec $timeout
        return [pscustomobject]@{
            Status = $r.StatusCode
            Text   = [Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
        }
    } catch { return $null }
}

function Wait-Ping([int]$seconds = 25) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        $r = Get-Api "/api/ping" 2
        if ($r -and $r.Status -eq 200) { return $true }
        Start-Sleep -Milliseconds 200
    }
    return $false
}

function Start-Exe([string]$errFile = "") {
    # WorkingDirectory 故意设 C:\Windows：模拟快捷方式/计划任务启动时 cwd 不对的真实场景
    # ⚠️ 必须带 serve 子命令：--port 是 `serve` 的参数，不是顶层参数。
    # 只写 `--port N` 的话 launcher 会原样透传给 argparse，直接报参数错退出（exit 2），
    # 表现为「等我 25 秒 ping 超时，然后说服务起不来」——2026-11-22 踩过一次。
    $exeArgs = @("serve", "--port", "$Port")
    if ($errFile) {
        return Start-Process -FilePath "$TestDir\Patrol.exe" -ArgumentList $exeArgs `
            -WorkingDirectory "C:\Windows" `
            -PassThru -NoNewWindow -RedirectStandardError $errFile `
            -RedirectStandardOutput ($errFile + ".out")
    }
    return Start-Process -FilePath "$TestDir\Patrol.exe" -ArgumentList $exeArgs `
        -WorkingDirectory "C:\Windows" -PassThru -WindowStyle Minimized
}

function Stop-Exe([int]$id) {
    if ($id) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
}

function Kill-Stale() {
    # 只杀我们自己的 Patrol.exe：进程名专有，不会误伤
    Get-Process -Name "Patrol" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

Write-Host ""
Write-Host "=== patrol exe 验收 ===" -ForegroundColor Cyan
# 端口不能写死：本机常驻服务占着 7712 / 7799，撞上会让测试实例绑不上就直接崩，
# 更要命的是所有 Get-Api / Post-Api 都会打到**真实服务**上——2026-11-22 这样把真实配置的
# max_items_per_run 写成了 7，测试还报「配置写回成功」。让系统分配端口，这个坑就不存在。
if ($Port -le 0) {
    $listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $Port = $listener.LocalEndpoint.Port
    $listener.Stop()
}

Write-Host "dist  : $DistPath"
Write-Host "测试位: $TestDir"
Write-Host "端口  : $Port"
Write-Host ""

# ── [0] 前置：产物存在 ──
if (-not (Test-Path "$DistPath\Patrol.exe")) {
    Write-Host "[致命] 找不到 $DistPath\Patrol.exe" -ForegroundColor Red
    Write-Host "归属：打包没成功 —— 先看 PyInstaller 输出，别往下走。" -ForegroundColor Yellow
    exit 1
}

Kill-Stale

# ── [1] 拷走再测 ──
if (Test-Path $TestDir) { Remove-Item $TestDir -Recurse -Force }
Copy-Item $DistPath $TestDir -Recurse
$n = (Get-ChildItem $TestDir -Recurse -File).Count
Add-Result "拷走再测" ($n -gt 10) "$n 个文件拷到 $TestDir" "文件数太少 = 拷贝不完整"

# ── [2] 无配置启动（第 8 条：首次使用场景）──
$sw = [Diagnostics.Stopwatch]::StartNew()
$script:proc = Start-Exe
$up = Wait-Ping 25
$sw.Stop()
Add-Result "无配置启动不崩" $up ("{0:N1} 秒起服务" -f $sw.Elapsed.TotalSeconds) `
    "起不来 → 可能是 _MEIPASS/配置路径；看同目录日志"

if (-not $up) {
    Stop-Exe $script:proc.Id
    Write-Host ""
    Write-Host "服务起不来，后面全部无法测。先解决这一条。" -ForegroundColor Red
    exit 1
}

# ── [3] ping ──
$r = Get-Api "/api/ping"
Add-Result "/api/ping" ($r -and $r.Status -eq 200) $(if ($r) { $r.Text.Trim() } else { "无响应" }) `
    "ping 不过 → 打包问题，别怀疑业务"

# ── [4] 首页（静态资源进包）──
$r = Get-Api "/"
$hasTitle = $r -and $r.Text -match "<title>"
Add-Result "首页 + 静态资源" ($r -and $r.Status -eq 200 -and $hasTitle) `
    $(if ($r) { "len=$($r.Text.Length)" } else { "无响应" }) `
    "白屏/404 → 漏 --add-data，检查 _internal\web\index.html"

# ── [5] 单实例（第二个应立即退出，且不打印 API 已起）──
$errFile = Join-Path $env:TEMP "patrol-verify-dup.txt"
Remove-Item $errFile -ErrorAction SilentlyContinue
$p2 = Start-Exe $errFile
Start-Sleep -Seconds 3
$exited = $p2.HasExited
if (-not $exited) { Stop-Exe $p2.Id }
$dupErr = if (Test-Path $errFile) { (Get-Content $errFile -ErrorAction SilentlyContinue) -join " " } else { "" }
$noStartMsg = ($dupErr -notmatch "API 已起")
$firstAlive = -not $script:proc.HasExited
$dupDetail = "第二个" + $(if ($exited) { "已退出" } else { "还在跑" }) + " / 第一个" + $(if ($firstAlive) { "还活着" } else { "崩了" })
Add-Result "单实例检测" ($exited -and $noStartMsg -and $firstAlive) $dupDetail `
    "第二个没退出 → SO_REUSEADDR 双绑；**第一个崩了也算失败**（否则「两个都崩」会假通过）"

# ── [6] init 生成配置 → sources 非空 ──
Stop-Exe $script:proc.Id
Start-Sleep -Milliseconds 800
& "$TestDir\Patrol.exe" init *> $null
$cfgPath = Join-Path $TestDir "patrol.config.json"
$cfgParsed = $null
if (Test-Path $cfgPath) {
    try { $cfgParsed = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { }
}
$cfgHasSources = $cfgParsed -and ($cfgParsed.PSObject.Properties.Name -contains "sources")
Add-Result "init 生成配置" ((Test-Path $cfgPath) -and [bool]$cfgHasSources) `
    $(if ($cfgHasSources) { "$((Get-Item $cfgPath).Length) 字节，JSON 可解析" } elseif (Test-Path $cfgPath) { "文件在但不是合法配置" } else { "没生成" }) `
    "没生成 → USER_FILE 路径错；不可解析 → 写了个坏文件"

$script:proc = Start-Exe
[void](Wait-Ping 25)
$r = Get-Api "/api/sources"
$srcOk = $r -and $r.Text -match '"sources"\s*:\s*\[\s*\{'
Add-Result "/api/sources 非空" $srcOk `
    $(if ($r) { "len=$($r.Text.Length)" } else { "无响应" }) `
    "空数组 → USER_FILE 指错位置（读到了默认值的空 sources）"

# ── [7] 配置写回 + 重启后还在 ──
$r = Post-Api "/api/config" @{ config = @{ limits = @{ max_items_per_run = 7 } } }
$onDisk = (Get-Content $cfgPath -Raw -Encoding UTF8) -match '"max_items_per_run"\s*:\s*7'
Add-Result "配置写回磁盘" ($r -and $r.Status -eq 200 -and $onDisk) `
    "写入状态 $($r.Status)" "没落盘 → 配置存进了临时目录，重启即丢"

Stop-Exe $script:proc.Id
Start-Sleep -Milliseconds 800
$script:proc = Start-Exe
[void](Wait-Ping 25)
$r2 = Get-Api "/api/config"
$still = $r2 -and ($r2.Text -match '"max_items_per_run"\s*:\s*7')
Add-Result "重启后配置仍在" $still $(if ($still) { "7 还在" } else { "丢了" }) `
    "丢了 → 写回路径不对，这是最容易被忽略的一条"

# ── [8] 真实抓取（联网，可选）──
if ($SkipFetch) {
    Add-Result "真实抓取" $false "SKIP（-SkipFetch）" "跳过不计入通过" -Skip
} else {
    $r = Post-Api "/api/fetch" @{} 120
    $added = if ($r) { [regex]::Match($r.Text, '"added"\s*:\s*(\d+)').Groups[1].Value } else { "" }
    # ⚠️ 不能只看顶层 ok:true——它只表示「接口没抛异常」。
    # **所有源都失败时仍返回 ok:true, added:0**，那样会假通过。
    $fetchOkSources = 0
    $fetchFailNames = ""
    if ($r -and $r.Status -eq 200) {
        try {
            $fj = $r.Text | ConvertFrom-Json
            $fetchOkSources = @($fj.sources | Where-Object { $_.ok }).Count
            # 带上失败原因，不只带源名：2026-11-21 一次 FAIL 只显示「失败源=GitHub Trending」，
            # 得人工去连才知道是被墙（sspai 200 / GitHub 超时）。原因写在 detail 里，一眼能判。
            $fetchFailNames = (@($fj.sources | Where-Object { -not $_.ok } |
                ForEach-Object {
                    if ($_.reason) { "$($_.source)（$($_.reason)）" } else { "$($_.source)" }
                }) -join "; ")
        } catch { }
    }
    # ⚠️ **网络类失败和代码类失败要分开判**（2026-11-23 改）。
    #
    # 上一版要求「每个源都 ok」，理由是 2026-11-21 B站源 TypeError 被「GitHub 成功」藏住。
    # 但那个理由针对的是**代码错误**；而 GitHub 在国内直连超时（10060）**是网络问题**，
    # 每次发版都可能随机挂 → 验收变成掷骰子，只能靠开代理骗过去。
    #
    # 新口径：**至少一个源成功（证明抓取链路能用）+ 没有任何代码类失败**。
    # 纯网络失败记进 detail，不判 FAIL——但会列出来，不藏。
    $netPattern = 'TimeoutError|ConnectionRefused|URLError|getaddrinfo|SSL|timed out|10060|10061|10054|Name or service'
    $codeFails = ""
    $netFails = ""
    if ($r -and $r.Status -eq 200) {
        try {
            $fj2 = $r.Text | ConvertFrom-Json
            $bad = @($fj2.sources | Where-Object { -not $_.ok })
            $codeBad = @($bad | Where-Object { -not ($_.reason -match $netPattern) })
            $netBad = @($bad | Where-Object { $_.reason -match $netPattern })
            $codeFails = (@($codeBad | ForEach-Object { "$($_.source)（$($_.reason)）" }) -join "; ")
            $netFails = (@($netBad | ForEach-Object { "$($_.source)" }) -join "; ")
        } catch { }
    }
    $okFetch = $r -and $r.Status -eq 200 -and ($fetchOkSources -gt 0) -and (-not $codeFails)
    $fetchDetail = "added=$added / 成功源=$fetchOkSources"
    if ($codeFails) { $fetchDetail += " / **代码失败**=$codeFails" }
    if ($netFails) { $fetchDetail += " / 网络失败（不算 FAIL）=$netFails" }
    Add-Result "真实抓取" $okFetch $fetchDetail `
        "看 detail：**代码失败**才是 bug（源崩了）；网络失败（超时/拒绝）不是代码问题"
}

# ── [9] 账本落点 ──
$db = Join-Path $TestDir "tmp\patrol.db"
$dbOk = (Test-Path $db) -and ((Get-Item $db).Length -gt 0)
Add-Result "账本落 exe 旁边" $dbOk `
    $(if (Test-Path $db) { "tmp\patrol.db $((Get-Item $db).Length) 字节" } else { "不存在" }) `
    "不在 → _db_path 落到 cwd 了（chdir 没生效）；0 字节 → 文件建了但没写进去"

# ── [10] 服务端兜底（4b，离线 mock 模型，不调真 API）──
# 这一条单列，是因为「改不存在的字段被拒」在主链路里是 LLM 自己拒的，
# 只能证明「模型守规矩」；这里把模型 mock 成乱来的，验证**最后一道闸**。
$guard = Join-Path $PSScriptRoot "verify-guard.py"
if (Test-Path $guard) {
    $prevEnc = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $gLines = & python $guard 2>&1
    $env:PYTHONIOENCODING = $prevEnc
    $gFail = @($gLines | Select-String "\[FAIL\]").Count
    $gPass = @($gLines | Select-String "\[PASS\]").Count
    Add-Result "服务端兜底 (4b)" (($gFail -eq 0) -and ($gPass -gt 0)) "$gPass 过 / $gFail 失败" `
        "有 FAIL → 模型乱来时能改掉配置，最后一道闸失效了"
} else {
    Add-Result "服务端兜底 (4b)" $false "找不到 verify-guard.py" "验收组件缺失"
}

# ── [11] ASR 降级路径（离线，不需要 faster-whisper）──
# 验收的是「没装时不崩、不拖慢」，不是「真的转出文字」——后者别人机器上永远做不到。
$asrGuard = Join-Path $PSScriptRoot "verify-asr.py"
if (Test-Path $asrGuard) {
    $prevEnc2 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $aLines = & python $asrGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc2
    $aFail = @($aLines | Select-String "\[FAIL\]").Count
    $aPass = @($aLines | Select-String "\[PASS\]").Count
    Add-Result "ASR 降级路径" (($aFail -eq 0) -and ($aPass -gt 0)) "$aPass 过 / $aFail 失败" `
        "有 FAIL → 没装 faster-whisper 时会崩或拖慢抓取"
} else {
    Add-Result "ASR 降级路径" $false "找不到 verify-asr.py" "验收组件缺失"
}

# ── [12] 写操作闸门（离线，**不会真的发评论**）──
# 对外发东西是红线：验收只看闸拦不拦得住，不测「能不能发成功」。
$writeGuard = Join-Path $PSScriptRoot "verify-write.py"
if (Test-Path $writeGuard) {
    $prevEnc3 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $wLines = & python $writeGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc3
    $wFail = @($wLines | Select-String "\[FAIL\]").Count
    $wPass = @($wLines | Select-String "\[PASS\]").Count
    Add-Result "写操作闸门" (($wFail -eq 0) -and ($wPass -gt 0)) "$wPass 过 / $wFail 失败" `
        "有 FAIL → 未启用或没 confirm 时可能真的发出去（红线）"
} else {
    Add-Result "写操作闸门" $false "找不到 verify-write.py" "验收组件缺失"
}

# ── [13] 源与配置兼容（离线，**不联网**）──
# 前面「真实抓取」用的是 init 生成的全新默认配置（只有 2 个源），
# 测不到「老用户带着二十几个源升级上来」——而升级恰恰最容易踩格式。
$srcGuard = Join-Path $PSScriptRoot "verify-sources.py"
if (Test-Path $srcGuard) {
    $prevEnc4 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $sLines = & python $srcGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc4
    $sFail = @($sLines | Select-String "\[FAIL\]").Count
    $sPass = @($sLines | Select-String "\[PASS\]").Count
    Add-Result "源与配置兼容" (($sFail -eq 0) -and ($sPass -gt 0)) "$sPass 过 / $sFail 失败" `
        "有 FAIL → 老配置升级后可能丢字段（分档写笔记、下载视频会静默失效）"
} else {
    Add-Result "源与配置兼容" $false "找不到 verify-sources.py" "验收组件缺失"
}

# ── [14] 方向池自动升降（离线，造账本跑规则）──
# 旧流程把「连续 N 轮零产出就降级」写在文档里靠人执行，现在接进 run_once 末尾自己算。
# 这一项验的是**规则真的会触发**，而不是「阈值定义存在」。
$evolveGuard = Join-Path $PSScriptRoot "verify-evolve.py"
if (Test-Path $evolveGuard) {
    $prevEnc5 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $eLines = & python $evolveGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc5
    $eFail = @($eLines | Select-String "\[FAIL\]").Count
    $ePass = @($eLines | Select-String "\[PASS\]").Count
    Add-Result "方向池自动升降" (($eFail -eq 0) -and ($ePass -gt 0)) "$ePass 过 / $eFail 失败" `
        "有 FAIL → 池子不会自己降级/停用，等于还是靠人判断"
} else {
    Add-Result "方向池自动升降" $false "找不到 verify-evolve.py" "验收组件缺失"
}

# ── [15] 池子驱动抓取（离线，验「算出来的池子真的决定抓什么」）──
# 上一项验池子会升降级；这一项验它**影响抓取**——
# 只有标签在变、抓的东西不变，等于没接上。
$dirGuard = Join-Path $PSScriptRoot "verify-directions.py"
if (Test-Path $dirGuard) {
    $prevEnc6 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $dLines = & python $dirGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc6
    $dFail = @($dLines | Select-String "\[FAIL\]").Count
    $dPass = @($dLines | Select-String "\[PASS\]").Count
    Add-Result "池子驱动抓取" (($dFail -eq 0) -and ($dPass -gt 0)) "$dPass 过 / $dFail 失败" `
        "有 FAIL → 手选与池子合成有误（观察池/停用的方向可能还在被抓）"
} else {
    Add-Result "池子驱动抓取" $false "找不到 verify-directions.py" "验收组件缺失"
}

# ── [16] 来源配额自动调整（离线，造账本跑规则）──
# 旧流程第八节另一半：产出率决定「多抓还是少抓」，原来也是靠人每 50 轮算一次。
$srcEvoGuard = Join-Path $PSScriptRoot "verify-sources-evolve.py"
if (Test-Path $srcEvoGuard) {
    $prevEnc7 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $seLines = & python $srcEvoGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc7
    $seFail = @($seLines | Select-String "\[FAIL\]").Count
    $sePass = @($seLines | Select-String "\[PASS\]").Count
    Add-Result "来源配额自动调整" (($seFail -eq 0) -and ($sePass -gt 0)) "$sePass 过 / $seFail 失败" `
        "有 FAIL → 配额不会自己调（或会来回震荡、或断网把好源停掉）"
} else {
    Add-Result "来源配额自动调整" $false "找不到 verify-sources-evolve.py" "验收组件缺失"
}

# ── [17] 巡检日报（离线，造账本生成 markdown）──
# 「不用会话提醒」最直接的一环：软件自己输出昨天的结果，不靠人来问。
$repGuard = Join-Path $PSScriptRoot "verify-report.py"
if (Test-Path $repGuard) {
    $prevEnc8 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $rLines = & python $repGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc8
    $rFail = @($rLines | Select-String "\[FAIL\]").Count
    $rPass = @($rLines | Select-String "\[PASS\]").Count
    Add-Result "巡检日报" (($rFail -eq 0) -and ($rPass -gt 0)) "$rPass 过 / $rFail 失败" `
        "有 FAIL → 日报生成不对，或没配目录时假装生成了"
} else {
    Add-Result "巡检日报" $false "找不到 verify-report.py" "验收组件缺失"
}

# ── [18] 开机自启（会真的注册一个**临时**计划任务再删掉，不碰真正的任务）──
# 「不用会话提醒」的前提：开机得有人把 serve 拉起来，崩了得自动重拉。
$autoGuard = Join-Path $PSScriptRoot "verify-autostart.py"
if (Test-Path $autoGuard) {
    $prevEnc9 = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $auLines = & python $autoGuard 2>&1
    $env:PYTHONIOENCODING = $prevEnc9
    $auFail = @($auLines | Select-String "\[FAIL\]").Count
    $auPass = @($auLines | Select-String "\[PASS\]").Count
    $auSkip = @($auLines | Select-String "\[SKIP\]").Count
    $auDetail = "$auPass 过 / $auFail 失败"
    if ($auSkip -gt 0) { $auDetail = $auDetail + " / 环境不允许注册计划任务（跳过 $auSkip）" }
    Add-Result "开机自启" (($auFail -eq 0) -and ($auPass -gt 0)) $auDetail `
        "有 FAIL → 自启脚本拼错，或装了之后留垃圾任务"
} else {
    Add-Result "开机自启" $false "找不到 verify-autostart.py" "验收组件缺失"
}

# ── [19] 永久笔记（离线，验解析规则与落盘格式，**不调模型**）──
# 旧流程最有价值的一层：不是摘要，是「下次遇到具体问题能做出不同选择」的一个想法。
$egGuard = Join-Path $PSScriptRoot "verify-evergreen.py"
if (Test-Path $egGuard) {
    $prevEncA = $env:PYTHONIOENCODING
    $env:PYTHONIOENCODING = "utf-8"
    $egLines = & python $egGuard 2>&1
    $env:PYTHONIOENCODING = $prevEncA
    $egFail = @($egLines | Select-String "\[FAIL\]").Count
    $egPass = @($egLines | Select-String "\[PASS\]").Count
    Add-Result "永久笔记" (($egFail -eq 0) -and ($egPass -gt 0)) "$egPass 过 / $egFail 失败" `
        "有 FAIL → 硬检验缺失也会写进去（那样永久笔记就退化成第二份摘要）"
} else {
    Add-Result "永久笔记" $false "找不到 verify-evergreen.py" "验收组件缺失"
}

# ── 收尾 ──
Stop-Exe $script:proc.Id
Kill-Stale
if (-not $KeepTestDir) { Remove-Item $TestDir -Recurse -Force -ErrorAction SilentlyContinue }

# ── 汇总 ──
$skipped = @($script:results | Where-Object { $_.Skipped }).Count
$tested = $script:results.Count - $skipped
$pass = @($script:results | Where-Object { $_.Pass -and -not $_.Skipped }).Count
$fail = $tested - $pass
Write-Host ""
$color = if ($fail -gt 0) { "Red" } elseif ($skipped -gt 0) { "Yellow" } else { "Green" }
Write-Host ("=== 结果：{0} 通过 / {1} 失败 / {2} 跳过（共 {3} 项）===" -f $pass, $fail, $skipped, $script:results.Count) -ForegroundColor $color
if ($fail -gt 0) {
    Write-Host ""
    Write-Host "失败项与归属：" -ForegroundColor Yellow
    $script:results | Where-Object { -not $_.Pass -and -not $_.Skipped } | ForEach-Object {
        Write-Host ("  - {0}：{1}" -f $_.Item, $_.Hint) -ForegroundColor Yellow
    }
}
if ($skipped -gt 0) {
    Write-Host ""
    Write-Host ("有 {0} 项被跳过——**不算验收完成**。去掉 -SkipFetch 重跑一次。" -f $skipped) -ForegroundColor Yellow
    $exitCode = 1
} elseif ($fail -gt 0) {
    $exitCode = 1
} else {
    $exitCode = 0
}

# 机器可读结果：给 release.ps1 这类上层脚本用。
# 为什么不解析上面那行中文汇总——中文经子进程控制台编码转一遍就可能是乱码，
# 「靠正则匹配人看的文字」会让上层脚本在不该失败的时候失败。
if ($ResultFile) {
    $payload = [pscustomobject]@{
        Total    = $script:results.Count
        Pass     = $pass
        Fail     = $fail
        Skipped  = $skipped
        ExitCode = $exitCode
        Items    = @($script:results | ForEach-Object {
            [pscustomobject]@{ Item = $_.Item; Pass = $_.Pass; Skipped = $_.Skipped; Detail = $_.Detail }
        })
    }
    try {
        [IO.File]::WriteAllText($ResultFile, ($payload | ConvertTo-Json -Depth 5 -Compress),
            (New-Object Text.UTF8Encoding($false)))
    } catch {
        Write-Host ("[警告] 写结果文件失败：{0}" -f $_.Exception.Message) -ForegroundColor Yellow
    }
}

exit $exitCode
