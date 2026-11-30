$ErrorActionPreference = 'Stop'

# Prepare the worktree interpreter before anything else.  Direct stage entries
# invoke `.venv/Scripts/python.exe`, so a missing browser must not leave a fresh
# worktree without the environment this script is responsible for creating.
uv sync --locked
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$python = Join-Path (Get-Location).Path '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw "uv sync did not create $python; run 'uv sync --locked' in the worktree root."
}

function Resolve-Browser {
    if ($env:TOY_HARNESS_BROWSER -and (Test-Path -LiteralPath $env:TOY_HARNESS_BROWSER)) {
        return (Resolve-Path -LiteralPath $env:TOY_HARNESS_BROWSER).Path
    }

    $candidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    }
    return $null
}

$browser = Resolve-Browser
if (-not $browser) {
    throw 'A Chromium browser is required. Set TOY_HARNESS_BROWSER to chrome.exe or msedge.exe.'
}

$env:TOY_HARNESS_BROWSER = $browser

node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --no-sync pytest -q -ra
exit $LASTEXITCODE