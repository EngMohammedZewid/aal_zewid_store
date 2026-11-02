$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path (Join-Path $PSScriptRoot ".."))
if ([string]::IsNullOrWhiteSpace($env:STORE_DB_PATH)) {
    Write-Error "Set STORE_DB_PATH to the same absolute database used at startup."
    exit 2
}
python tools/local_production.py stop
exit $LASTEXITCODE
