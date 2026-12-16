$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path (Join-Path $PSScriptRoot ".."))
$names = @(
    "STORE_ENV",
    "STORE_DB_PATH",
    "STORE_FRONTEND_DIST",
    "STORE_LOG_PATH",
    "STORE_MANAGER_PASSWORD",
    "STORE_CASHIER_PASSWORD"
)
foreach ($name in $names) {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ([string]::IsNullOrWhiteSpace($value)) {
        Write-Error "Set $name before starting the local runtime."
        exit 2
    }
}
if ($env:STORE_ENV -ne "production") {
    Write-Error "STORE_ENV must be production."
    exit 2
}
if ($env:STORE_CONFIRM_PRODUCTION_DATABASE -eq "1") {
    Write-Error "STORE_CONFIRM_PRODUCTION_DATABASE must be the absolute path of the database being launched. It does not authorize schema migrations."
    exit 2
}
if (-not $env:STORE_PORT) { $env:STORE_PORT = "8070" }
if (-not $env:STORE_WORKERS) { $env:STORE_WORKERS = "1" }
$env:STORE_OPEN_BROWSER = "1"
python tools/local_production.py start
exit $LASTEXITCODE
