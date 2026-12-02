<#
.SYNOPSIS
    One-command portable Windows bootstrapper for WebSearchCrawl v2.0.
.DESCRIPTION
    Creates an isolated runtime under -AppRoot (defaults to WSC_APP_ROOT, existing
    D:\Apps\WebSearchCrawl, or %LOCALAPPDATA%\WebSearchCrawl), installs permissive
    Python wheels via uv or venv+pip, optionally compiles the native Go thin CLI
    (wsc.exe), installs .cmd wrappers, and runs the 5-layer health doctor.
.EXAMPLE
    .\scripts\bootstrap.ps1
.EXAMPLE
    .\scripts\bootstrap.ps1 -Profile full -WithBrowsers -SyncClients
.EXAMPLE
    .\scripts\bootstrap.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$AppRoot = "",
    [ValidateSet("core", "full")]
    [string]$Profile = "core",
    [switch]$WithBrowsers,
    [switch]$SyncClients,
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
    param(
        [string]$Exe,
        [string[]]$ArgList
    )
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

Write-Host "WebSearchCrawl v2.0 Portable Bootstrap" -ForegroundColor Green
Write-Host "  Source  : $SrcRoot"
Write-Host "  Runtime : $AppRoot"
Write-Host "  Profile : $Profile (WithBrowsers=$WithBrowsers, SyncClients=$SyncClients)"

$env:WSC_SRC_ROOT = $SrcRoot
$env:WSC_APP_ROOT = $AppRoot

# 1. Create runtime directory skeleton and persist source root pointer
Invoke-Step "Initialize isolated runtime directories under $AppRoot" {
    foreach ($sub in @("bin", "config", "state", "cache", "logs", "work", "browsers", "backups")) {
        New-Item -ItemType Directory -Force -Path (Join-Path $AppRoot $sub) | Out-Null
    }
    Set-Content -Path (Join-Path $AppRoot "config\src_root.txt") -Value $SrcRoot -Encoding UTF8 -NoNewline
}

# 2. Provision Python 3.12 virtualenv (prefer uv for speed, fall back to python -m venv)
$uv = Get-Command uv -ErrorAction SilentlyContinue
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $uv -and -not $py) {
    throw "Neither 'uv' nor 'python' was found in PATH. Install Python 3.11+ or uv (https://docs.astral.sh/uv/) first."
}

if (-not (Test-Path $VenvPy)) {
    if ($uv) {
        Invoke-Step "Create Python virtualenv via uv" {
            Invoke-Native $uv.Source @("venv", "--python", "3.12", $VenvDir)
        }
    } else {
        Invoke-Step "Create Python virtualenv via python -m venv" {
            Invoke-Native $py.Source @("-m", "venv", $VenvDir)
        }
    }
} else {
    Write-Host "[wsc-bootstrap] Reusing existing virtualenv: $VenvDir" -ForegroundColor DarkCyan
}

# 3. Install root package (core + docs or full) + local Agent-Reach fork
$extraGroup = if ($Profile -eq "full") { "full,dev" } else { "docs,dev" }
$extras = ".[$extraGroup]"
$editableSpec = "${SrcRoot}[$extraGroup]"
if ($uv) {
    Invoke-Step "Install WebSearchCrawl ($extras) and Agent-Reach via uv pip" {
        Invoke-Native $uv.Source @("pip", "install", "--python", $VenvPy, "-e", $editableSpec)
        if (Test-Path (Join-Path $AgentReachSrc "pyproject.toml")) {
            Invoke-Native $uv.Source @("pip", "install", "--python", $VenvPy, "--no-deps", "-e", $AgentReachSrc)
        }
    }
} else {
    Invoke-Step "Install WebSearchCrawl ($extras) and Agent-Reach via pip" {
        Invoke-Native $VenvPy @("-m", "pip", "install", "--upgrade", "pip")
        Invoke-Native $VenvPy @("-m", "pip", "install", "--prefer-binary", "-e", $editableSpec)
        if (Test-Path (Join-Path $AgentReachSrc "pyproject.toml")) {
            Invoke-Native $VenvPy @("-m", "pip", "install", "--no-deps", "-e", $AgentReachSrc)
        }
    }
}

# 4. Optional browser engine provisioning
if ($WithBrowsers) {
    Invoke-Step "Install Patchright Chromium binary under $AppRoot\browsers\playwright" {
        $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $AppRoot "browsers\playwright"
        Invoke-Native $VenvPy @("-m", "patchright", "install", "chromium")
    }
}

# 5. Build native Go thin CLI (wsc.exe) when Go 1.22+ is available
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
} elseif (-not $SkipGo) {
    Write-Host "[wsc-bootstrap] Go not found in PATH; skipping optional wsc.exe build (Python wrappers still work)." -ForegroundColor Yellow
}

# 6. Install .cmd CLI wrappers into $AppRoot\bin
$wrapperScript = Join-Path $SrcRoot "scripts\install_wrappers.py"
if (Test-Path $wrapperScript) {
    Invoke-Step "Generate CLI wrappers in $BinDir" {
        Invoke-Native $VenvPy @($wrapperScript)
    }
}

# 7. Optional cross-client MCP / Skill / PATH sync
if ($SyncClients) {
    $syncScript = Join-Path $SrcRoot "scripts\sync_mcp_and_skills.py"
    Invoke-Step "Sync MCP servers, skills, rules, and User PATH across local AI clients" {
        Invoke-Native $VenvPy @($syncScript)
    }
}

# 8. Run health diagnostics & license firewall
Invoke-Step "Run health check (doctor.py --offline) and license firewall" {
    Invoke-Native $VenvPy @((Join-Path $SrcRoot "scripts\doctor.py"), "--offline")
    Invoke-Native $VenvPy @((Join-Path $SrcRoot "scripts\license_audit.py"), "--strict")
}

Write-Host "`nBootstrap complete. Add '$BinDir' to PATH (or rerun with -SyncClients)." -ForegroundColor Green
