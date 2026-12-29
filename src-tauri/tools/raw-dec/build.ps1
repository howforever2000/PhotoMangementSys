<#
.SYNOPSIS
  构建可选 RAW 解码组件（raw-dec.exe + libraw.dll），产出可直接挂 Release 的两个文件。

.DESCRIPTION
  组件不进主项目的 cargo 构建链：主项目是 `cargo build`（Rust + tauri），
  C++ 工具链只服务这一个解码器，所以构建与打包都在这里闭环。

  产物落在 <repo>/src-tauri/tools/raw-dec/dist/rawcodec/：
    raw-dec.exe   —— 本目录的 main.cpp 编出来的极小外壳
    libraw.dll    —— LibRaw 官方 Win64 二进制（MIT/LGPL/CDDL 双许可，见 THIRD-PARTY）

  这两个文件**必须同目录**：exe 按工作目录加载 dll，`raw_codec.rs` 拉起子进程时
  把 current_dir 钉在组件目录上。

.PARAMETER LibRawZip
  LibRaw Win64 官方包路径（LibRaw-0.21.4-Win64.zip）。
  不给则自动下载到 tools/raw-dec/cache/。

.PARAMETER SkipDownload
  只用 cache 里已有的包，不联网。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File src-tauri/tools/raw-dec/build.ps1

.EXAMPLE
  # 用自己编译的 LibRaw（比如打了补丁或要新机身支持）
  powershell -File build.ps1 -LibRawZip D:\deps\LibRaw-0.22.3-Win64.zip
#>
param(
  [string]$LibRawZip = "",
  [string]$LibRawVersion = "0.21.4",
  [switch]$SkipDownload
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cache = Join-Path $here "cache"
$work = Join-Path $here "build"
$dist = Join-Path $here "dist\rawcodec"
New-Item -ItemType Directory -Force -Path $cache, $work, $dist | Out-Null

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

# ---------------------------------------------------------------------------
# 1. 拿 LibRaw 官方 Win64 包（含 lib/libraw.lib 与 bin/libraw.dll）
# ---------------------------------------------------------------------------
if (-not $LibRawZip) {
  $LibRawZip = Join-Path $cache "LibRaw-$LibRawVersion-Win64.zip"
}
if (-not (Test-Path $LibRawZip)) {
  if ($SkipDownload) { throw "找不到 LibRaw 包且指定了 -SkipDownload：$LibRawZip" }
  $url = "https://www.libraw.org/data/LibRaw-$LibRawVersion-Win64.zip"
  Write-Step "下载 $url"
  Invoke-WebRequest -Uri $url -OutFile $LibRawZip -UseBasicParsing
}

Write-Step "解包 $LibRawZip"
$extract = Join-Path $work "libraw"
if (Test-Path $extract) { Remove-Item -Recurse -Force $extract }
Expand-Archive -Path $LibRawZip -DestinationPath $extract -Force

# 官方包内层目录名随版本变化：找 libraw.lib / libraw.dll 的实际位置，不写死路径
$lib = Get-ChildItem -Path $extract -Recurse -Filter "libraw.lib" | Select-Object -First 1
$dll = Get-ChildItem -Path $extract -Recurse -Filter "libraw.dll" | Select-Object -First 1
$inc = Get-ChildItem -Path $extract -Recurse -Directory -Filter "libraw" |
  Where-Object { Test-Path (Join-Path $_.FullName "libraw.h") } | Select-Object -First 1
if (-not $lib) { throw "包里没有 libraw.lib（检查 LibRaw 版本包是否完整）" }
if (-not $dll) { throw "包里没有 libraw.dll" }
if (-not $inc) { throw "包里没有 libraw/libraw.h" }
Write-Step "lib=$($lib.FullName)"
Write-Step "dll=$($dll.FullName)"

# ---------------------------------------------------------------------------
# 2. 找 MSVC（不依赖用户已开「开发者命令提示」）
# ---------------------------------------------------------------------------
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (Test-Path $vswhere) {
  $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
  if ($vsPath) {
    $vcvars = Join-Path $vsPath "VC\Auxiliary\Build\vcvars64.bat"
    if (Test-Path $vcvars) { $env:AK_VCVARS = $vcvars }
  }
}
if (-not $env:AK_VCVARS -and -not (Get-Command cl.exe -ErrorAction SilentlyContinue)) {
  throw "找不到 MSVC（cl.exe）。请安装 Visual Studio Build Tools 的「使用 C++ 的桌面开发」组件。"
}

# ---------------------------------------------------------------------------
# 3. 编译外壳（静态运行库 /MT：目标机不需要 VC++ 运行库）
#    关键：/MT 让 exe 不依赖 vcruntime140.dll，用户机器上少一个失败点
# ---------------------------------------------------------------------------
Write-Step "编译 raw-dec.exe"
$cl = @"
@echo off
$(if ($env:AK_VCVARS) { "call `"$env:AK_VCVARS`" >nul" })
cl /nologo /EHsc /O2 /MT /std:c++17 /W3 `
   /I "$($inc.FullName)" `
   "$here\main.cpp" `
   /link /LIBPATH:"$($lib.DirectoryName)" libraw.lib ws2_32.lib `
   /OUT:"$dist\raw-dec.exe"
"@
$bat = Join-Path $work "build.bat"
Set-Content -Path $bat -Value $cl -Encoding OEM
& cmd /c $bat
if ($LASTEXITCODE -ne 0) { throw "cl.exe 失败（退出码 $LASTEXITCODE）" }

Copy-Item $dll.FullName (Join-Path $dist "libraw.dll") -Force

# ---------------------------------------------------------------------------
# 4. 自检 + 校验和
# ---------------------------------------------------------------------------
Write-Step "自检 raw-dec --version"
$ver = & (Join-Path $dist "raw-dec.exe") --version
Write-Host "  $ver"

Write-Step "产物"
Get-ChildItem $dist | ForEach-Object {
  $h = (Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()
  "{0,-14} {1,10:N0} B  sha256={2}" -f $_.Name, $_.Length, $h
}

Write-Host @"

下一步（发布组件的口径）：
  1) 把 dist\rawcodec\{raw-dec.exe,libraw.dll} 传成 Release 资产：
       gh release create rawcodec-1.0 dist/rawcodec/* --title "RAW codec 1.0" `
          --notes "可选 RAW 解码组件（LibRaw $LibRawVersion）"
  2) 上面打印的 sha256 填进 src-tauri/src/model_dl.rs 的 RAW_CODEC 的 pin：
       pin: Some(HfPin { revision: "", sha256: "<64 位小写>" })
     —— 有 pin 才是「同尺寸损坏也能拦住」，否则只做体积下限校验。
  3) 换解码器版本 = 换 Release 的 tag 与 model_dl 里的 URL，主程序不用发版。
"@ -ForegroundColor Yellow
