# Full acceptance regression for one worktree.
# Usage (from any directory):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-acceptance.ps1
# The script enters its own repository root, syncs the worktree-local virtual
# environment from the committed uv.lock, then runs the Node and Python suites.
# Every failed step exits with that step's own exit code.
[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'
# uv writes progress to stderr; when a caller merges the streams into one log
# those lines must stay informational instead of aborting the run.
$PSNativeCommandUseErrorActionPreference = $false

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repoRoot
Write-Host "Repository: $repoRoot"

function Invoke-AcceptanceStep {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )
    Write-Host "==> $Name"
    & $Command
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Host "!! $Name failed with exit code $code" -ForegroundColor Red
        exit $code
    }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host '!! uv is required but was not found on PATH' -ForegroundColor Red
    exit 127
}
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Host '!! node (Node.js 20+) is required but was not found on PATH' -ForegroundColor Red
    exit 127
}

# --locked keeps the worktree venv exactly on the committed uv.lock and creates
# it in a fresh worktree, where .venv does not exist yet.
Invoke-AcceptanceStep 'uv sync --locked' { uv sync --locked }
# Node suite: static page contracts plus the chat, operation and browser tests.
# Browser tests stay skipped unless TOY_HARNESS_BROWSER is set.
Invoke-AcceptanceStep 'node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs' {
    node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs
}
# --no-sync: run pytest against exactly the environment synced above.
Invoke-AcceptanceStep 'uv run --no-sync python -m pytest -q -ra' {
    uv run --no-sync python -m pytest -q -ra
}

Write-Host 'Acceptance regression passed.'
exit 0
