#Requires -Version 5.1
<#
.SYNOPSIS
    Read-only gate before enabling autonomous Warrior PAPER entries.
.DESCRIPTION
    Checks installed PAPER configuration and critical regression tests.
    Never changes .env, launches Atlas, submits orders, or touches ledgers.
    This is a prerequisite, not proof of broker fills or protective exits.
.EXAMPLE
    .\tools\atlas-warrior-paper-readiness.ps1
#>
[CmdletBinding()]
param([string]$PythonPath)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    $PythonPath = Join-Path $Root ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "READINESS_PYTHON_NOT_FOUND"
}

$Running = @(Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^(python|pythonw)\.exe$' -and
    $_.CommandLine -match 'app\.gui\.app'
})
if ($Running.Count -gt 0) {
    throw "READINESS_ATLAS_MUST_BE_STOPPED"
}

$Check = @'
from app.configuration import load_configuration
from app.configuration.models import PaperSymbolAuthorizationMode

config = load_configuration()
checks = {
    "PAPER_ENVIRONMENT": config.environment.value == "PAPER",
    "LIVE_DISABLED": config.live_trading_enabled is False,
    "TRADING_CLIENT_PAPER": config.trading is not None and config.trading.environment.value == "PAPER",
    "WARRIOR_ONLY_AUTH_SCOPE": (
        config.paper_symbol_authorization_mode == PaperSymbolAuthorizationMode.DYNAMIC_WARRIOR
        or (
            config.paper_symbol_authorization_mode == PaperSymbolAuthorizationMode.STATIC_ALLOWLIST
            and bool(config.allowed_symbols)
        )
    ),
    "GROK_ENTRIES_DISABLED": config.grok_paper_entries_enabled is False,
    "QUICK_SCALPER_DISABLED": config.quick_scalper_enabled is False,
}
for name, ok in checks.items():
    print(f"READINESS_{name}={'PASS' if ok else 'FAIL'}", flush=True)
if not all(checks.values()):
    raise SystemExit(2)
print("READINESS_CONFIGURATION_PASS", flush=True)
'@

# PowerShell 5.1 can strip nested double quotes from native-command -c
# arguments. Execute the exact here-string as a temporary Python source file.
$CheckPath = Join-Path ([IO.Path]::GetTempPath()) (
    "atlas-paper-readiness-" + [guid]::NewGuid().ToString("N") + ".py"
)
$PreviousPythonPath = [Environment]::GetEnvironmentVariable("PYTHONPATH", "Process")
Push-Location $Root
try {
    # A script launched from TEMP would otherwise search TEMP, not the repo,
    # for the app package. Preserve the previous Python import path.
    $env:PYTHONPATH = if ([string]::IsNullOrWhiteSpace($PreviousPythonPath)) {
        $Root
    } else {
        $Root + [IO.Path]::PathSeparator + $PreviousPythonPath
    }
    $Check | Set-Content -LiteralPath $CheckPath -Encoding UTF8
    Write-Host "=== WARRIOR PAPER CONFIGURATION SAFETY ==="
    & $PythonPath $CheckPath
    if ($LASTEXITCODE -ne 0) { throw "READINESS_CONFIGURATION_FAILED" }

    $Targets = @(
        "tests/paper_gateway",
        "tests/paper_order_book",
        "tests/warrior_momentum",
        "tests/strategies/test_autonomous_paper_bridge.py",
        "tests/test_paper_position_protection_integrity.py",
        "tests/integration/test_paper_restart_exit_projection.py"
    )

    foreach ($Target in $Targets) {
        if (-not (Test-Path -LiteralPath (Join-Path $Root $Target))) {
            throw "READINESS_TEST_TARGET_MISSING"
        }
    }

    # Use fresh external temp storage: old repo-local pytest basetemp
    # directories may be inaccessible and cause mass fixture setup errors.
    # Preserve evidence on failure. Stop at the first error rather than
    # allowing hundreds of cascading fixture errors.
    $TestRoot = Join-Path ([IO.Path]::GetTempPath()) (
        "atlas-warrior-readiness-tests-" + [guid]::NewGuid().ToString("N")
    )
    New-Item -ItemType Directory -Path $TestRoot | Out-Null
    $TestTemp = Join-Path $TestRoot "pytest"
    Write-Host "READINESS_TEST_ARTIFACT_DIRECTORY=$TestRoot"
    Write-Host "=== ENTRY, PROTECTION AND RECOVERY REGRESSIONS ==="
    & $PythonPath -m pytest -x -q --tb=short "--basetemp=$TestTemp" @Targets
    $TestExit = $LASTEXITCODE
    Write-Host "READINESS_REGRESSION_EXIT=$TestExit"
    if ($TestExit -ne 0) { throw "READINESS_REGRESSIONS_FAILED" }

    Write-Host "READINESS_PAPER_ENTRY_PREFLIGHT_PASS"
    Write-Host "READINESS_AUTONOMOUS_ENTRY_NOT_STARTED"
    Write-Host "READINESS_FILL_AND_EXIT_RUNTIME_VALIDATION_STILL_REQUIRED"
}
finally {
    [Environment]::SetEnvironmentVariable("PYTHONPATH", $PreviousPythonPath, "Process")
    if (Test-Path -LiteralPath $CheckPath) {
        Remove-Item -LiteralPath $CheckPath -Force -ErrorAction SilentlyContinue
    }
    Pop-Location
}
