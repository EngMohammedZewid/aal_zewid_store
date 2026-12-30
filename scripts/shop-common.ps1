# Shared by install-shop.ps1, start-shop.ps1 and update-shop.ps1. Windows PowerShell 5.1.
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $Repo ".venv\Scripts\python.exe"

function Invoke-Step([string]$Name, [scriptblock]$Command) {
    Write-Host "- $Name"
    & $Command | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "$Name failed (exit code $LASTEXITCODE)." }
}

function Install-Packages {
    Invoke-Step "Python packages" { & $VenvPython -m pip install --quiet --disable-pip-version-check -r (Join-Path $Repo "requirements-runtime.txt") }
}

function Build-Screens([switch]$Packages) {
    Push-Location (Join-Path $Repo "frontend")
    try {
        if ($Packages) { Invoke-Step "Screen packages" { npm.cmd ci --no-audit --no-fund --loglevel=error } }
        Invoke-Step "Building the screens" { npm.cmd run build --silent }
    } finally { Pop-Location }
}

function Read-ShopConfig([string]$DataDir) {
    $path = Join-Path $DataDir "shop.json"
    if (-not (Test-Path -LiteralPath $path)) { throw "$path was not found. Run install-shop.ps1 first." }
    Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
}

function Set-ShopEnvironment($Config, [string]$DataDir) {
    $env:STORE_ENV = "production"
    $env:STORE_DB_PATH = $Config.database
    $env:STORE_FRONTEND_DIST = Join-Path $Repo "frontend\dist"
    $env:STORE_LOG_PATH = Join-Path $DataDir "logs\store.log"
    $env:STORE_PORT = [string]$Config.port
    $env:STORE_WORKERS = "1"
    $env:STORE_OPEN_BROWSER = "0"
    $env:STORE_BACKUP_DIR = Join-Path $DataDir "backups"
    $env:STORE_BACKUP_EXTRA_DIR = [string]$Config.extra_backup_dir
}

function Test-Shop($Config) {
    try {
        $health = Invoke-RestMethod -Uri "http://localhost:$($Config.port)/api/health" -TimeoutSec 5
        return ($health.database -eq "ok" -and $health.frontend -eq $true)
    } catch { return $false }
}

function Start-Shop($Config, [string]$DataDir) {
    if (Test-Shop $Config) { return }
    Set-ShopEnvironment $Config $DataDir
    $errors = Join-Path $DataDir "logs\startup-error.log"
    $process = Start-Process -FilePath $VenvPython -ArgumentList "tools\local_production.py", "start" -WorkingDirectory $Repo -WindowStyle Hidden -RedirectStandardError $errors -PassThru
    for ($i = 0; $i -lt 60; $i++) {
        if (Test-Shop $Config) { return }
        if ($process.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }
    $detail = (Get-Content -LiteralPath $errors -Tail 3 -ErrorAction SilentlyContinue) -join " "
    throw "The store did not start. $detail See $errors"
}

function Stop-Shop($Config, [string]$DataDir) {
    if (-not (Test-Shop $Config)) { return }
    Set-ShopEnvironment $Config $DataDir
    $process = Get-Process -Id (Get-Content -LiteralPath "$($Config.database).runtime.json" -Raw | ConvertFrom-Json).pid
    Invoke-Step "Stopping the store" { & $VenvPython (Join-Path $Repo "tools\local_production.py") stop }
    if (-not $process.WaitForExit(90000)) { throw "The store is still running." }
}
