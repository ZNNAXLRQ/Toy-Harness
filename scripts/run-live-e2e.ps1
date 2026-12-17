# Real-LLM Browser E2E Runner (opt-in; consumes real API quota).
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-live-e2e.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-live-e2e.ps1 -Provider openai -Model gpt-5.6-sol
param(
    [ValidateSet('deepseek', 'openai', '')]
    [string]$Provider = '',
    [string]$Model = ''
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)

if (-not $env:TOY_HARNESS_BROWSER) {
    $candidates = @()
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if (-not $base) { continue }
        $candidates += Join-Path $base 'Google\Chrome\Application\chrome.exe'
        $candidates += Join-Path $base 'Microsoft\Edge\Application\msedge.exe'
    }
    $browser = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $browser) {
        throw 'Chrome, Edge or Chromium is required. Set TOY_HARNESS_BROWSER.'
    }
    $env:TOY_HARNESS_BROWSER = $browser
}

if ($Provider) { $env:TOY_HARNESS_LIVE_PROVIDER = $Provider }
if ($Model) { $env:TOY_HARNESS_LIVE_MODEL = $Model }

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

uv sync --locked
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

node --test tests/live-e2e/browser-live.test.mjs
exit $LASTEXITCODE
