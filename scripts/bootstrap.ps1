<#
.SYNOPSIS
    One-command portable Windows bootstrapper for WebSearchCrawl v4.2.
.DESCRIPTION
    Creates an isolated runtime under -AppRoot (defaults to WSC_APP_ROOT, existing
    D:\Apps\WebSearchCrawl, or %LOCALAPPDATA%\WebSearchCrawl), installs permissive
    Python wheels via uv or venv+pip, compiles the native Go thin CLI (wsc.exe),
    and runs `wsc doctor` + `wsc audit` (tach + SPDX License Firewall).
#>
[CmdletBinding()]
param(
    [string]$AppRoot = "",
    [ValidateSet("core", "full")]
    [string]$Profile = "core",
    [switch]$SkipGo,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$SrcRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if (-not $AppRoot) {
    if ($env:WSC_APP_ROOT) {
        $AppRoot = $env:WSC_APP_ROOT
    } elseif (Test-Path "D:\Apps\WebSearchCrawl") {
        $AppRoot = "D:\Apps\WebSearchCrawl"
    } else {
        $AppRoot = Join-Path $env:LOCALAPPDATA "WebSearchCrawl"
    }
}

$VenvDir = Join-Path $AppRoot "venv"
$VenvPy  = Join-Path $VenvDir "Scripts\python.exe"
$BinDir  = Join-Path $AppRoot "bin"
$GoDir   = Join-Path $SrcRoot "daemon\cli-go"
$AgentReachSrc = Join-Path $SrcRoot "search\agent-reach"

function Invoke-Native {
    param([string]$Exe, [string[]]$ArgList)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Exe @ArgList
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed (exit $LASTEXITCODE): $Exe $($ArgList -join ' ')"
        }
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-Step {
    param([string]$Label, [scriptblock]$Action)
    Write-Host "[wsc-bootstrap] $Label" -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host "  (dry-run skipped)" -ForegroundColor DarkGray
        return
    }
    & $Action
}

Write-Host "WebSearchCrawl v4.2 Portable Bootstrap" -ForegroundColor Green
Write-Host "  Source  : $SrcRoot"
Write-Host "  Runtime : $AppRoot"
Write-Host "  Profile : $Profile"

$env:WSC_SRC_ROOT = $SrcRoot
$env:WSC_APP_ROOT = $AppRoot

Invoke-Step "Initialize isolated runtime directories under $AppRoot" {
    foreach ($sub in @("bin", "config", "state", "cache", "status", "out", "archive", "browsers", "local")) {
        New-Item -ItemType Directory -Force -Path (Join-Path $AppRoot $sub) | Out-Null
    }
}

$uv = Get-Command uv -ErrorAction SilentlyContinue
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $uv -and -not $py) {
    throw "Neither 'uv' nor 'python' was found in PATH. Install Python 3.11+ or uv first."
}

if (-not (Test-Path $VenvPy)) {
    if ($uv) {
        Invoke-Step "Create Python 3.12 virtualenv via uv" {
            Invoke-Native $uv.Source @("venv", "--python", "3.12", $VenvDir)
        }
    } else {
        Invoke-Step "Create Python virtualenv via python -m venv" {
            Invoke-Native $py.Source @("-m", "venv", $VenvDir)
        }
    }
}

$extraGroup = if ($Profile -eq "full") { "full,dev" } else { "dev" }
$editableSpec = "${SrcRoot}[$extraGroup]"
if ($uv) {
    Invoke-Step "Install WebSearchCrawl (.[$extraGroup]) and Agent-Reach via uv pip" {
        Invoke-Native $uv.Source @("pip", "install", "--python", $VenvPy, "-e", $editableSpec)
        if (Test-Path (Join-Path $AgentReachSrc "pyproject.toml")) {
            Invoke-Native $uv.Source @("pip", "install", "--python", $VenvPy, "--no-deps", "-e", $AgentReachSrc)
        }
    }
} else {
    Invoke-Step "Install WebSearchCrawl (.[$extraGroup]) and Agent-Reach via pip" {
        Invoke-Native $VenvPy @("-m", "pip", "install", "--prefer-binary", "-e", $editableSpec)
        if (Test-Path (Join-Path $AgentReachSrc "pyproject.toml")) {
            Invoke-Native $VenvPy @("-m", "pip", "install", "--no-deps", "-e", $AgentReachSrc)
        }
    }
}

$go = Get-Command go -ErrorAction SilentlyContinue
if (-not $SkipGo -and $go -and (Test-Path (Join-Path $GoDir "go.mod"))) {
    Invoke-Step "Compile native Go thin CLI -> $BinDir\wsc.exe" {
        Push-Location $GoDir
        try {
            Invoke-Native $go.Source @("build", "-ldflags=-s -w", "-o", (Join-Path $BinDir "wsc.exe"), ".")
        } finally {
            Pop-Location
        }
    }
}

Invoke-Step "Run v4.2 health doctor & tach/SPDX audit gate" {
    Invoke-Native $VenvPy @("-m", "wsc.surfaces.cli", "doctor")
    Invoke-Native $VenvPy @("-m", "wsc.surfaces.cli", "audit")
}

Write-Host "`nBootstrap complete. Add '$BinDir' to PATH." -ForegroundColor Green
