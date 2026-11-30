$ErrorActionPreference = 'Stop'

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
$syncOutput = Join-Path $PWD 'acceptance-uv-sync.log'
cmd /c "uv sync --locked > `"$syncOutput`" 2>&1"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --no-sync pytest -q -ra
exit $LASTEXITCODE