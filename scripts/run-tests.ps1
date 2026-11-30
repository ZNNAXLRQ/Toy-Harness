# Stage acceptance entry.
# Switches to the repository root, resolves a local Chromium browser, syncs the
# locked Python environment, then runs the Node and Python suites. Any failure
# stops the run and returns that exit code.

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)

if (-not $env:TOY_HARNESS_BROWSER) {
    $candidates = @()
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $base) { continue }
        $candidates += Join-Path $base 'Google\Chrome\Application\chrome.exe'
        $candidates += Join-Path $base 'Microsoft\Edge\Application\msedge.exe'
    }
    $candidates += '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'
    $browser = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $browser) {
        throw 'Chrome, Edge or Chromium is required for browser acceptance. Set TOY_HARNESS_BROWSER to its absolute path.'
    }
    $env:TOY_HARNESS_BROWSER = $browser
}

# Keep Python test output readable when the workflow captures the log.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

uv sync --locked
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --no-sync pytest -q -ra
exit $LASTEXITCODE
