# Entry point for running the test suite.
# Always uses the project venv so Playwright and all dev dependencies are available.
# Usage: .\test.ps1 [pytest args...]
# Examples:
#   .\test.ps1 -q
#   .\test.ps1 tests/common/test_deletion_agent.py -v
#   .\test.ps1 -k "test_name" -v

$VenvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Error @"
ERROR: .venv not found at $VenvPython

Run setup first:
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  pip install -e ".[dev,browser]"
  playwright install chromium
"@
    exit 1
}

& $VenvPython -m pytest @args
exit $LASTEXITCODE
