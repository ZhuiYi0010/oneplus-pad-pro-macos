# SPDX-License-Identifier: BSD-2-Clause-Patent
<#
.SYNOPSIS
一加平板 Pro（OPD2404 / OPD2403）Windows 原生刷机、升级与恢复引导入口。
#>
[CmdletBinding()]
param(
    [ValidateSet("install", "upgrade", "restore", "status")]
    [string]$Action = "",

    [switch]$TabletWifi,
    [switch]$LaunchWizard,
    [switch]$EraseAndroidData,
    [string]$Proxy = "",
    [string]$Serial = "",
    [string]$Ipsw = "",
    [string]$InstallerImg = "",
    [string]$ReleaseBase = "",
    [string]$Version = "",
    [string]$CacheDir = "",
    [ValidateSet("auto", "serial", "adb")]
    [string]$Transport = "auto",
    [string]$Port = "",
    [int]$AndroidGib = 0,
    [int]$DataGib = 0,
    [string]$WifiSsid = "",
    [string]$WifiPsk = "",
    [ValidateSet("", "open", "wpa2-psk", "wpa3-sae")]
    [string]$WifiSecurity = "",
    [string]$TabletProxy = "",
    [string]$AccountUser = "",
    [string]$AccountPassword = "",
    [switch]$NoAutoLogin,
    [string]$MacosHost = "",
    [string]$MacosUser = "pad",
    [int]$MacosPort = 22,
    [switch]$Reboot,
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PadInstall = Join-Path $RepoRoot "scripts\pad_install.py"

function Show-Usage {
    Write-Host "一加平板 Pro macOS Windows 引导工具"
    Write-Host ""
    Write-Host "用法："
    Write-Host "  .\install-windows.bat [参数]"
    Write-Host "  pwsh -File scripts\win_install.ps1 -Action install|upgrade|restore|status [参数]"
    Write-Host ""
    Write-Host "常用参数："
    Write-Host "  -Action <操作>       install（首次安装）、upgrade（无损升级）、restore（恢复原厂）、status（状态查询）"
    Write-Host "  -EraseAndroidData    首次安装时清空原有 Android 用户数据（默认保留原有 Android 数据并无损缩容）"
    Write-Host "  -AndroidGib <数值>   指定保留给 Android 的容量（单位 GiB，最小 24，与 -DataGib 互斥）"
    Write-Host "  -DataGib <数值>      指定 macOS 数据分区容量（单位 GiB，最小 32，与 -AndroidGib 互斥）"
    Write-Host "  -TabletWifi          引导平板触控安装向导并由平板直连 Wi-Fi 拉取修补，默认由电脑缓存后经 USB 推送"
    Write-Host "  -LaunchWizard        在 Android 下完成加密数据分区在线预整理后，直接启动平板 3K 触控安装界面（由你在屏幕上自选容量、连网并确认安装）"
    Write-Host "  -Proxy <地址>        指定下载代理，例如 http://127.0.0.1:7897（默认自动读取系统代理）"
    Write-Host "  -Ipsw <路径或地址>   使用本地 macOS 镜像文件或自定义下载地址"
    Write-Host "  -InstallerImg <路径> 使用本地平板内存安装镜像"
    Write-Host "  -Serial <序列号>     多台设备同时连接时指定目标平板序列号"
    Write-Host "  -AccountUser <名称>  首次安装预置的 macOS 管理员用户名（默认 pad）"
    Write-Host "  -AccountPassword <密> 首次安装预置的 macOS 管理员密码（默认 oneplus）"
    Write-Host "  -NoAutoLogin         关闭首次开机自动登录，改为在登录界面使用屏幕软键盘输入密码"
    Write-Host "  -MacosHost <IP>      免退回 Android：搭配 -Action upgrade 通过局域网 SSH 直推升级运行中的 macOS"
    Write-Host "  -MacosUser <名称>    搭配 -MacosHost 使用的平板 SSH 用户名（默认 pad）"
    Write-Host "  -MacosPort <端口>    搭配 -MacosHost 使用的平板 SSH 端口（默认 22）"
    Write-Host "  -Reboot              搭配 -MacosHost 升级完成后自动重启平板"
    Write-Host "  -DryRun              仅检查设备并预览执行步骤，不重启也不写入存储"
    Write-Host "  -Yes                 预览后直接执行，跳过交互确认"
}

function Find-Python {
    param(
        [switch]$RequireCrypto,
        [switch]$RequireZstd
    )
    $hasSystemZstd = $null -ne (Get-Command "zstd" -ErrorAction SilentlyContinue)
    $candidates = @(
        @{ Exe = "python"; Prefix = @() },
        @{ Exe = "py"; Prefix = @("-3") }
    )
    foreach ($item in $candidates) {
        $cmd = Get-Command $item.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $verText = & $cmd.Source @($item.Prefix + @("-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')")) 2>$null
            if ($LASTEXITCODE -eq 0 -and $verText) {
                $parts = $verText.Trim().Split(".")
                if ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 11)) {
                    if ($RequireCrypto) {
                        & $cmd.Source @($item.Prefix + @("-c", "from cryptography.hazmat.primitives.asymmetric import padding, rsa")) 2>$null
                        if ($LASTEXITCODE -ne 0) { continue }
                    }
                    if ($RequireZstd -and -not $hasSystemZstd) {
                        & $cmd.Source @($item.Prefix + @("-c", "
try:
    from compression import zstd
except ImportError:
    import zstandard
")) 2>$null
                        if ($LASTEXITCODE -ne 0) { continue }
                    }
                    return @{ Exe = $cmd.Source; Prefix = $item.Prefix; Version = $verText.Trim() }
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Ensure-PlatformTools {
    $cacheRoot = Join-Path $RepoRoot ".cache"
    $localDir = Join-Path $cacheRoot "platform-tools"
    $nestedDir = Join-Path $localDir "platform-tools"
    foreach ($candidate in @($localDir, $nestedDir)) {
        if (Test-Path -LiteralPath (Join-Path $candidate "adb.exe")) {
            $env:PATH = "$candidate;$env:PATH"
            break
        }
    }
    $adb = Get-Command "adb" -ErrorAction SilentlyContinue
    $fastboot = Get-Command "fastboot" -ErrorAction SilentlyContinue
    if ($adb -and $fastboot) {
        return $true
    }
    Write-Host "未检测到 Android Platform-Tools（adb / fastboot），正在从 Google 官方服务器自动下载便携版..." -ForegroundColor Cyan
    try {
        New-Item -ItemType Directory -Force -Path $cacheRoot | Out-Null
        $zipPath = Join-Path $cacheRoot "platform-tools-win.zip"
        Invoke-WebRequest -Uri "https://dl.google.com/android/repository/platform-tools-latest-windows.zip" -OutFile $zipPath -UseBasicParsing
        Expand-Archive -LiteralPath $zipPath -DestinationPath $cacheRoot -Force
        Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath (Join-Path $localDir "adb.exe")) {
            $env:PATH = "$localDir;$env:PATH"
        }
    } catch {
        Write-Host "自动下载 Android Platform-Tools 失败：$($_.Exception.Message)" -ForegroundColor Yellow
    }
    $adb = Get-Command "adb" -ErrorAction SilentlyContinue
    $fastboot = Get-Command "fastboot" -ErrorAction SilentlyContinue
    if (-not $adb -or -not $fastboot) {
        Write-Host "缺少 Android Platform-Tools（adb 或 fastboot）。" -ForegroundColor Red
        Write-Host "请将其加入系统 PATH，或解压放置到：$localDir"
        return $false
    }
    return $true
}

function Ensure-WindowsUsbDriver {
    try {
        $adbOut = & adb devices 2>$null
        $fbOut = & fastboot devices 2>$null
        $hasAdbDev = ($adbOut | Where-Object { $_ -match '^\S+\s+(device|unauthorized|recovery)\b' }).Count -gt 0
        $hasFbDev = ($fbOut | Where-Object { $_ -match '^\S+\s+fastboot\b' }).Count -gt 0
        if ($hasAdbDev -or $hasFbDev) {
            return
        }
        $pnpMatches = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
            $_.InstanceId -match '^USB\\(VID_22D9|VID_18D1)' -and $_.InstanceId -notmatch 'PID_D001' -and (
                $_.Class -eq 'USBDevice' -or $_.FriendlyName -match 'ADB|Android' -or $_.Status -ne 'OK'
            )
        })
        if ($pnpMatches.Count -eq 0) {
            return
        }
        Write-Host "检测到一加平板已连接 USB，但当前 Windows 缺少 Android ADB / Fastboot 接口标识，正在自动配置驱动..." -ForegroundColor Cyan
        $cacheRoot = Join-Path $RepoRoot ".cache"
        New-Item -ItemType Directory -Force -Path $cacheRoot | Out-Null
        $infPath = Join-Path $cacheRoot "usb_driver\android_winusb.inf"
        if (-not (Test-Path -LiteralPath $infPath)) {
            try {
                $usbZip = Join-Path $cacheRoot "usb_driver_win.zip"
                Invoke-WebRequest -Uri "https://dl.google.com/android/repository/latest_usb_driver_windows.zip" -OutFile $usbZip -UseBasicParsing
                Expand-Archive -LiteralPath $usbZip -DestinationPath $cacheRoot -Force
                Remove-Item -LiteralPath $usbZip -Force -ErrorAction SilentlyContinue
            } catch {
            }
        }
        $fixScript = Join-Path $cacheRoot "fix_oneplus_usb.ps1"
        @'
$adbGuid = '{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}'
$inf = Join-Path $PSScriptRoot 'usb_driver\android_winusb.inf'
if (Test-Path -LiteralPath $inf) { pnputil.exe /add-driver $inf /install | Out-Null }
Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Enum\USB' -ErrorAction SilentlyContinue |
  Where-Object { $_.PSChildName -match '^(VID_22D9|VID_18D1)' -and $_.PSChildName -notmatch 'PID_D001' } | ForEach-Object {
    Get-ChildItem $_.PSPath -ErrorAction SilentlyContinue | ForEach-Object {
      $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
      if (($p.CompatibleIDs -join ';') -match 'Class_ff&SubClass_42') {
        $dp = Join-Path $_.PSPath 'Device Parameters'
        if (-not (Test-Path $dp)) { New-Item $dp -Force | Out-Null }
        New-ItemProperty -Path $dp -Name 'DeviceInterfaceGUIDs' -PropertyType MultiString -Value @($adbGuid) -Force | Out-Null
      }
    }
  }
Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
  Where-Object { $_.InstanceId -match '^USB\\(VID_22D9|VID_18D1)' -and $_.InstanceId -notmatch 'PID_D001' -and ($_.Class -eq 'USBDevice' -or $_.Status -ne 'OK') } |
  ForEach-Object { pnputil.exe /restart-device $_.InstanceId | Out-Null }
'@ | Set-Content -LiteralPath $fixScript -Encoding UTF8
        Write-Host "请在弹出的 Windows 管理员权限提示框中点击“是”以完成 USB 接口绑定..." -ForegroundColor Yellow
        Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $fixScript) -Wait
        & adb kill-server 2>$null | Out-Null
        Start-Sleep -Seconds 2
        & adb start-server 2>$null | Out-Null
        Write-Host "USB 接口绑定已完成。若平板屏幕弹出“允许 USB 调试吗？”，请勾选始终允许并点确定。" -ForegroundColor Green
    } catch {
    }
}

function Detect-SystemProxy {
    if ($Proxy) { return $Proxy }
    foreach ($name in @("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")) {
        $val = [Environment]::GetEnvironmentVariable($name)
        if ($val -and $val.Trim()) { return $val.Trim() }
    }
    try {
        $reg = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
        if ($reg -and $reg.ProxyEnable -eq 1 -and $reg.ProxyServer) {
            $raw = [string]$reg.ProxyServer
            if ($raw -match "https=([^;]+)") {
                $raw = $Matches[1]
            } elseif ($raw -match "http=([^;]+)") {
                $raw = $Matches[1]
            } elseif ($raw.Contains(";")) {
                $raw = $raw.Split(";")[0]
            }
            if ($raw -notmatch "^https?://") {
                $raw = "http://$raw"
            }
            return $raw
        }
    } catch {
    }
    return ""
}

if ($Help) {
    Show-Usage
    exit 0
}

if ($AndroidGib -gt 0 -and $DataGib -gt 0) {
    Write-Host "-AndroidGib 与 -DataGib 只能指定其中一项。" -ForegroundColor Red
    exit 2
}

if (-not (Test-Path -LiteralPath $PadInstall)) {
    Write-Host "未找到核心引导脚本：$PadInstall" -ForegroundColor Red
    exit 1
}

$py = Find-Python
if (-not $py) {
    Write-Host "未检测到 Python 3.11 或更高版本，请先安装 Python 并勾选添加到 PATH。" -ForegroundColor Red
    exit 1
}

if (-not (Ensure-PlatformTools)) {
    exit 1
}

$effectiveProxy = Detect-SystemProxy

if ($TabletWifi -and $LaunchWizard) {
    Write-Host "-TabletWifi 与 -LaunchWizard 只能指定其中一项。" -ForegroundColor Red
    exit 2
}

if ($LaunchWizard -and -not $Action) {
    $Action = "install"
}

$PromptPartitionSize = $false

if (-not $Action) {
    Write-Host "一加平板 Pro macOS Windows 引导工具"
    Write-Host "----------------------------------------"
    Write-Host "  1. 安装 macOS 双系统（电脑代理缓存 + USB 一键安装）"
    Write-Host "  2. 启动平板屏幕触控安装向导（在平板屏幕上自选容量分配并联网安装）"
    Write-Host "  3. 无损升级 macOS（保留数据与上一版回退槽）"
    Write-Host "  4. 恢复原厂 Android 分区与引导"
    Write-Host "  5. 仅检查设备并预览安装计划"
    Write-Host "  0. 退出"
    Write-Host ""
    $choice = Read-Host "请选择操作编号 [1]"
    if (-not $choice) { $choice = "1" }
    switch ($choice.Trim()) {
        "1" { $Action = "install" }
        "2" { $Action = "install"; $LaunchWizard = $true }
        "3" { $Action = "upgrade" }
        "4" { $Action = "restore" }
        "5" { $Action = "install"; $DryRun = $true; $PromptPartitionSize = $true }
        "0" { exit 0 }
        default {
            Write-Host "无效选择：$choice" -ForegroundColor Red
            exit 2
        }
    }
    if ($Action -eq "install" -and -not $EraseAndroidData) {
        Write-Host ""
        Write-Host "原厂 Android 数据处理方式："
        Write-Host "  1. 保留原有 Android 数据并无损调整分区（默认推荐）"
        Write-Host "  2. 清空原有 Android 用户数据后重新分盘"
        $dataChoice = Read-Host "请选择数据策略 [1]"
        if ($dataChoice.Trim() -eq "2") {
            $EraseAndroidData = $true
        }
    }
    if ($Action -in @("install", "upgrade") -and -not $TabletWifi -and -not $LaunchWizard) {
        Write-Host ""
        Write-Host "下载与修补方式："
        Write-Host "  1. 电脑端下载缓存并通过 USB 推送至平板组装（默认）"
        Write-Host "  2. 引导平板触控安装向导，由平板连接 Wi-Fi 独立拉取修补"
        $modeChoice = Read-Host "请选择方式 [1]"
        if ($modeChoice.Trim() -eq "2") {
            $TabletWifi = $true
        }
    }
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8:replace"

Write-Host ""
if ($Action -in @("install", "upgrade") -and -not $DryRun) {
    $needZstd = (-not $TabletWifi -and -not $LaunchWizard)
    $py = if ($needZstd) { Find-Python -RequireCrypto -RequireZstd } else { Find-Python -RequireCrypto }
    if (-not $py) {
        Write-Host "校验与解压完整发布包需要 Python 3.11+ 以及 cryptography、zstandard 依赖（或系统已安装 zstd）。" -ForegroundColor Red
        Write-Host "请先在命令行执行：python -m pip install cryptography zstandard" -ForegroundColor Yellow
        exit 1
    }
}
if ($Action -in @("install", "upgrade", "restore") -and -not $DryRun) {
    Ensure-WindowsUsbDriver
}

Write-Host "Python 版本：$($py.Version)"
if ($effectiveProxy) {
    Write-Host "下载代理：$effectiveProxy"
} else {
    Write-Host "下载代理：直连"
}

if ($Action -eq "status") {
    $argsList = @($py.Prefix + @($PadInstall, "status"))
    if ($Serial) { $argsList += @("--serial", $Serial) }
    & $py.Exe @argsList
    exit $LASTEXITCODE
}

if ($Action -eq "upgrade" -and $MacosHost) {
    $argsList = @($py.Prefix + @($PadInstall, "push-macos", "--host", $MacosHost, "--user", $MacosUser, "--port", [string]$MacosPort))
    if ($effectiveProxy) { $argsList += @("--proxy", $effectiveProxy) }
    if ($Ipsw)           { $argsList += @("--ipsw", $Ipsw) }
    if ($ReleaseBase)    { $argsList += @("--release-base", $ReleaseBase) }
    if ($Version)        { $argsList += @("--version", $Version) }
    if ($CacheDir)       { $argsList += @("--cache-dir", $CacheDir) }
    if ($Reboot)         { $argsList += "--reboot" }
    if ($DryRun)         { $argsList += "--dry-run" }
    if ($Yes)            { $argsList += "--yes" }
    & $py.Exe @argsList
    exit $LASTEXITCODE
}

$modeName = if ($LaunchWizard) { "tablet-wizard" } elseif ($TabletWifi) { "tablet-wifi" } else { "host-usb" }
$argsList = @($py.Prefix + @($PadInstall, "bootstrap", "--action", $Action, "--mode", $modeName, "--transport", $Transport))

if ($Action -eq "install") {
    if ($EraseAndroidData) {
        $argsList += "--erase-userdata"
    } else {
        $argsList += "--keep-android-data"
    }
}
if ($effectiveProxy)  { $argsList += @("--proxy", $effectiveProxy) }
if ($Serial)          { $argsList += @("--serial", $Serial) }
if ($Ipsw)            { $argsList += @("--ipsw", $Ipsw) }
if ($InstallerImg)    { $argsList += @("--installer-img", $InstallerImg) }
if ($ReleaseBase)     { $argsList += @("--release-base", $ReleaseBase) }
if ($Version)         { $argsList += @("--version", $Version) }
if ($CacheDir)        { $argsList += @("--cache-dir", $CacheDir) }
if ($Port)            { $argsList += @("--port", $Port) }
if ($AndroidGib -gt 0){ $argsList += @("--android-gib", [string]$AndroidGib) }
if ($DataGib -gt 0)   { $argsList += @("--data-gib", [string]$DataGib) }
if ($WifiSsid)        { $argsList += @("--wifi-ssid", $WifiSsid) }
if ($WifiPsk)         { $argsList += @("--wifi-psk", $WifiPsk) }
if ($WifiSecurity)    { $argsList += @("--wifi-security", $WifiSecurity) }
if ($TabletProxy)     { $argsList += @("--tablet-proxy", $TabletProxy) }
if ($AccountUser)     { $argsList += @("--account-user", $AccountUser) }
if ($AccountPassword) { $argsList += @("--account-password", $AccountPassword) }
if ($NoAutoLogin)     { $argsList += "--no-auto-login" }
if ($PromptPartitionSize -and $AndroidGib -le 0 -and $DataGib -le 0 -and -not $LaunchWizard) {
    $argsList += "--prompt-partition-size"
}
if ($DryRun)          { $argsList += "--dry-run" }
if ($Yes)             { $argsList += "--yes" }

& $py.Exe @argsList
exit $LASTEXITCODE
