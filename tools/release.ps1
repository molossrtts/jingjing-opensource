<#
release.ps1 —— 千里目（Patrol）一条命令发版

解决的痛：以前发版是「照 README 手敲一长串 PyInstaller 命令 → 手动跑验收 →
自己记版本号 → 自己复制一份归档」。四步全靠人记，漏一步就出一版来路不明的东西。

顺序固定，任一步失败立刻停（不会带着脏状态往下走）：

  1. 读内核版本（唯一真源：tools\patrol\__init__.py，不在这边另存一份）
  2. （可选 -Bump）改内核版本号，先备份 .py
  3. 检查打包工程 git 是否干净（tag 必须打在干净的树上）
  4. PyInstaller 打包 → dist\Patrol\
  5. 跑 verify-exe.ps1（要求 0 失败 且 0 跳过；跳过不算验收完成）
  6. 断言 exe 自报版本 == 内核版本（防「打包用了旧内核」）
  7. git tag vX.Y.Z
  8. 归档 releases\vX.Y.Z\ + RELEASE.md（含 SHA256 和内核指纹）

用法：
  powershell -NoProfile -ExecutionPolicy Bypass -File .\release.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\release.ps1 -Bump patch
  powershell -NoProfile -ExecutionPolicy Bypass -File .\release.ps1 -AllowSkipFetch
  powershell -NoProfile -ExecutionPolicy Bypass -File .\release.ps1 -SkipVerify   # 不推荐

退出码：0 = 发版成功；1 = 任一步失败

⚠️ 这个文件含中文，必须是 UTF-8 with BOM，否则 PowerShell 5.1 按 GBK 解会语法错。
#>

param(
    [string]$Version = "",                                   # 省略 = 读内核 __init__.py
    [ValidateSet("", "patch", "minor", "major")][string]$Bump = "",
    [switch]$SkipVerify,                                     # 跳过验收（会在 RELEASE.md 里留痕）
    [switch]$AllowSkipFetch,                                 # 允许验收里「真实抓取」被跳过（带水分发版）
    [switch]$AllowDirty,                                     # 允许工作区有未提交改动（不推荐）
    [switch]$NoTag,
    [switch]$NoArchive,
    [string]$KernelPath = "",                                # 省略 = 用下面 $DefaultKernel
    [string]$PyInstallerPath = "D:\tools\pyinstaller"
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot

# 内核源码在主区（唯一真源）。换机器发版时改这里，或传 -KernelPath。
$DefaultKernel = "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools\patrol"
if (-not $KernelPath) { $KernelPath = $DefaultKernel }
$ToolsPath = Split-Path -Parent $KernelPath
$KernelInit = Join-Path $KernelPath "__init__.py"

function Fail([string]$msg, [string]$hint = "") {
    Write-Host ""
    Write-Host "[失败] $msg" -ForegroundColor Red
    if ($hint) { Write-Host "        $hint" -ForegroundColor Yellow }
    exit 1
}

function Step([string]$msg) {
    Write-Host ""
    Write-Host "── $msg" -ForegroundColor Cyan
}

# PowerShell 5.1 坑：$ErrorActionPreference = "Stop" 时，**原生命令往 stderr 写任何一行**
# （哪怕只是 PyInstaller 的 "122 INFO:"）都会被当成 NativeCommandError 终止整个脚本。
# 所以每一处调外部程序都裹这一层：只在这次调用期间放成 Continue，退出码自己判断。
function Invoke-Native {
    param([scriptblock]$Block, [string]$Redirect = "")
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($Redirect) {
            & $Block *> $Redirect
            return ""
        }
        return (& $Block 2>&1 | Out-String)
    } finally {
        $ErrorActionPreference = $prev
    }
}

# ── 1. 前置检查 ──
Step "1/8 前置检查"
if (-not (Test-Path $KernelInit)) {
    Fail "找不到内核 $KernelInit" "内核不在预期位置？用 -KernelPath 指定，或先核对主区是否还在 C 盘"
}
if (-not (Test-Path (Join-Path $Root "launcher.py"))) { Fail "当前目录不像打包工程" }
if (-not (Test-Path (Join-Path $Root "verify-exe.ps1"))) { Fail "缺 verify-exe.ps1" }

# 版本真源：直接问内核要，不读文件正则（正则会把注释里的示例也算进去）
$kernelVersion = (Invoke-Native { & python -c "import sys;sys.path.insert(0,r'$ToolsPath');import patrol;print(patrol.__version__)" }).Trim()
$verCode = $LASTEXITCODE
if ($verCode -ne 0 -or $kernelVersion -notmatch '^\d+\.\d+\.\d+$') {
    Fail "读不到内核版本（得到：$kernelVersion）" "先跑 python -c `"import sys;sys.path.insert(0,r'$ToolsPath');import patrol`" 看报错"
}
Write-Host ("    内核版本：{0}" -f $kernelVersion)

# ── 2.（可选）改版本号 ──
if ($Bump) {
    Step "2/8 改版本号（$Bump）"
    $parts = $kernelVersion.Split(".")
    $maj = [int]$parts[0]; $min = [int]$parts[1]; $pat = [int]$parts[2]
    switch ($Bump) {
        "major" { $maj++; $min = 0; $pat = 0 }
        "minor" { $min++; $pat = 0 }
        "patch" { $pat++ }
    }
    $newVer = "$maj.$min.$pat"
    # 备份位置改到打包工程的 .tmp\（2026-11-26）：
    # 以前直接把 .bak 写在主区内核源码目录里，每发一版留一个 __init__.py.bak-*-bump，
    # 一个下午能留几十个，把 tools\patrol\ 堆得很乱（2026-11-26 一次清了 103 个）。
    # 主区现在有 git 了（能 diff 能回滚），这份备份只剩「bump 失败时退回原版本」一个用途，
    # 放工程目录就够，不该污染内核源码目录。
    $bakDir = Join-Path $Root ".tmp"
    if (-not (Test-Path $bakDir)) { New-Item -ItemType Directory -Path $bakDir -Force | Out-Null }
    $bak = Join-Path $bakDir ("__init__.py.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-bump")
    Copy-Item $KernelInit $bak -Force
    $bumpPy = Join-Path $env:TEMP "patrol-bumpver.py"
    @"
import io, re, sys
p, new = sys.argv[1], sys.argv[2]
s = io.open(p, encoding='utf-8').read()
s2, n = re.subn(r'__version__\s*=\s*"[^"]+"', '__version__ = "%s"' % new, s, count=1)
if n != 1:
    print('ERR: __version__ not found'); sys.exit(2)
io.open(p, 'w', encoding='utf-8', newline='\n').write(s2)
print(new)
"@ | Out-File -FilePath $bumpPy -Encoding utf8
    $bumped = (Invoke-Native { & python $bumpPy $KernelInit $newVer }).Trim()
    $bumpCode = $LASTEXITCODE
    Remove-Item $bumpPy -Force -ErrorAction SilentlyContinue
    if ($bumpCode -ne 0 -or $bumped -ne $newVer) { Fail "改版本号失败：$bumped" "备份在 $bak" }
    $kernelVersion = $newVer
    Write-Host ("    {0} → {1}（备份 {2}）" -f $kernelVersion, $newVer, (Split-Path -Leaf $bak))
} else {
    Step "2/8 改版本号（跳过，-Bump 未给）"
}

# 命令行给了 -Version 就必须和内核一致，否则等于在造两个版本号
if ($Version -and $Version -ne $kernelVersion) {
    Fail "-Version $Version 与内核版本 $kernelVersion 不一致" "版本号只有一处真源（内核 __init__.py）；要改版本请用 -Bump，或先改内核"
}
$Version = $kernelVersion
$Tag = "v$Version"

# git 干净检查
$dirty = (Invoke-Native { git -C $Root status --porcelain }).Trim()
if ($dirty -and -not $AllowDirty) {
    Write-Host $dirty -ForegroundColor DarkGray
    Fail "打包工程有未提交改动，tag 会指向一棵脏树" "先 git commit；确认无所谓时加 -AllowDirty"
}

# ── 3~4. 打包 ──
Step "3/8 打包（PyInstaller）"
$env:PYTHONPATH = $PyInstallerPath
New-Item -ItemType Directory -Force -Path (Join-Path $Root "build") | Out-Null
$logFile = Join-Path $Root "build\pyinstaller.log"
Invoke-Native -Redirect $logFile -Block {
    & python -m PyInstaller --noconfirm --clean --onedir --console --name Patrol `
        --paths $ToolsPath `
        --add-data "$KernelPath\web;web" `
        --distpath (Join-Path $Root "dist") `
        --workpath (Join-Path $Root "build") `
        --specpath $Root `
        (Join-Path $Root "launcher.py")
}
$buildCode = $LASTEXITCODE
if ($buildCode -ne 0) {
    Write-Host "    PyInstaller 最后 20 行：" -ForegroundColor DarkGray
    Get-Content $logFile -Tail 20 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host "      $_" -ForegroundColor DarkGray }
    Fail "PyInstaller 失败（exit $buildCode）" "完整日志：$logFile"
}
$exePath = Join-Path $Root "dist\Patrol\Patrol.exe"
if (-not (Test-Path $exePath)) { Fail "打包产物不存在：$exePath" "看 $logFile" }
$fileCount = (Get-ChildItem (Join-Path $Root "dist\Patrol") -Recurse -File).Count
Write-Host ("    dist\Patrol\  {0} 个文件，Patrol.exe {1:N2} MB" -f $fileCount, ((Get-Item $exePath).Length / 1MB))

# ── 5. 验收 ──
Step "4/8 验收（verify-exe.ps1）"
$verifyResult = [pscustomobject]@{ Pass = 0; Fail = 0; Skip = 0; Ran = $false; Text = "" }
if ($SkipVerify) {
    Write-Host "    [警告] -SkipVerify：这一版没有验收" -ForegroundColor Yellow
} else {
    $resFile = Join-Path $env:TEMP ("patrol-verify-" + [guid]::NewGuid().ToString("N") + ".json")
    $verifyArgs = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", (Join-Path $Root "verify-exe.ps1"),
        "-DistPath", (Join-Path $Root "dist\Patrol"), "-ResultFile", $resFile
    )
    $verifyOut = Invoke-Native { & powershell @verifyArgs }
    $verifyCode = $LASTEXITCODE
    $verifyResult.Ran = $true
    $verifyResult.Text = $verifyOut
    Write-Host $verifyOut.TrimEnd()
    if (-not (Test-Path $resFile)) {
        Fail ("验收没写出结果文件（exit $verifyCode）") "验收脚本自己崩在汇总之前？单独跑一次看输出"
    }
    $jr = [IO.File]::ReadAllText($resFile, (New-Object Text.UTF8Encoding($false))) | ConvertFrom-Json
    Remove-Item $resFile -Force -ErrorAction SilentlyContinue
    $verifyResult.Pass = [int]$jr.Pass
    $verifyResult.Fail = [int]$jr.Fail
    $verifyResult.Skip = [int]$jr.Skipped
    if ($verifyCode -ne 0 -or $verifyResult.Fail -gt 0) {
        Fail ("验收未通过：{0} 失败" -f $verifyResult.Fail) "失败项与归属见上面的输出；修完再发版"
    }
    if ($verifyResult.Skip -gt 0 -and -not $AllowSkipFetch) {
        Fail ("有 {0} 项被跳过——跳过不算验收完成" -f $verifyResult.Skip) "去掉 -AllowSkipFetch / -SkipFetch 重跑；确认要带水分发版时加 -AllowSkipFetch"
    }
}

# ── 6. 版本自报一致性 ──
Step "5/8 exe 版本自报"
$exeOut = (Invoke-Native { & $exePath --version }).Trim()
$exeVer = [regex]::Match($exeOut, '(\d+\.\d+\.\d+)').Groups[1].Value
if ($exeVer -ne $Version) {
    Fail ("exe 自报 {0}，内核是 {1}" -f $exeOut, $Version) "打包可能用了旧内核（--paths 指错）或 exe 没重打"
}
Write-Host ("    Patrol.exe --version → {0}" -f $exeOut)

# ── 7. tag ──
Step "6/8 git tag"
if ($NoTag) {
    Write-Host "    -NoTag：不打 tag"
} else {
    $exists = (Invoke-Native { git -C $Root tag -l $Tag }).Trim()
    if ($exists) { Fail "tag $Tag 已存在" "版本号没变？用 -Bump patch 升一版，或换 -Version（需与内核一致）" }
    $tagOut = Invoke-Native { git -C $Root tag -a $Tag -m "Patrol $Tag（内核 $Version，验收 $($verifyResult.Pass) 过 / $($verifyResult.Skip) 跳过）" }
    if ($LASTEXITCODE -ne 0) { Fail "打 tag 失败" "git config user.name / user.email 配了吗？" }
    if ($tagOut.Trim()) { Write-Host $tagOut.Trim() }
    Write-Host ("    已打 tag {0}" -f $Tag)
}

# ── 8. 归档 ──
Step "7/8 归档"
$relDir = Join-Path $Root "releases\$Tag"
if ($NoArchive) {
    Write-Host "    -NoArchive：不归档"
} else {
    if (Test-Path $relDir) { Remove-Item $relDir -Recurse -Force }
    Copy-Item (Join-Path $Root "dist\Patrol") $relDir -Recurse -Force
    $exeSha = (Get-FileHash (Join-Path $relDir "Patrol.exe") -Algorithm SHA256).Hash
    $kernelSha = (Get-FileHash $KernelInit -Algorithm SHA256).Hash
    $commit = (Invoke-Native { git -C $Root rev-parse --short HEAD }).Trim()
    $verifyLine = if ($SkipVerify) { "**未验收（-SkipVerify）**" } else { "{0} 通过 / {1} 失败 / {2} 跳过" -f $verifyResult.Pass, $verifyResult.Fail, $verifyResult.Skip }
    $md = @"
# Patrol $Tag

| 项 | 值 |
|---|---|
| 打包时间 | $(Get-Date -Format "yyyy-MM-dd HH:mm:ss") |
| 内核版本 | $Version（tools\patrol\__init__.py） |
| 内核 __init__.py SHA256 | $kernelSha |
| 打包工程 commit | $commit |
| 验收 | $verifyLine |
| 产物 | $(Split-Path -Leaf $relDir)\（$fileCount 个文件） |
| Patrol.exe SHA256 | $exeSha |

## 怎么验这一版

    .\Patrol.exe --version          # 应输出：patrol $Version

发这一版之前跑的是：release.ps1（同目录上两级）。
"@
    # RELEASE.md 用无 BOM UTF-8 写（Markdown 不需要 BOM，带 BOM 有些编辑器会显示成怪字符）
    [IO.File]::WriteAllText((Join-Path $relDir "RELEASE.md"), $md, (New-Object Text.UTF8Encoding($false)))
    Write-Host ("    {0}（{1:N1} MB）" -f $relDir, ((Get-ChildItem $relDir -Recurse -File | Measure-Object Length -Sum).Sum / 1MB))
    Write-Host ("    Patrol.exe SHA256 {0}" -f $exeSha)
}

# ── 摘要 ──
Step "8/8 完成"
$verifySummary = if ($SkipVerify) { "未验收" } elseif ($verifyResult.Skip -gt 0) { "$($verifyResult.Pass) 过 / $($verifyResult.Skip) 跳过（带水分）" } else { "$($verifyResult.Pass) 过 / 0 跳过" }
Write-Host ""
Write-Host ("发版完成：{0}  验收：{1}" -f $Tag, $verifySummary) -ForegroundColor Green
Write-Host ("产物：{0}" -f (Join-Path $Root "dist\Patrol\Patrol.exe"))
if (-not $NoTag) { Write-Host ("tag ：{0}（git push 才会到远端）" -f $Tag) }
exit 0
