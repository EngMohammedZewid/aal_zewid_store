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
    # The store listens on 127.0.0.1 only. Asking for "localhost" tries ::1 first, which can use up the whole
    # timeout on some PCs, and a system proxy can too. The store still requires "localhost" as the host name.
    $response = $null
    try {
        $request = [Net.HttpWebRequest]::Create("http://127.0.0.1:$($Config.port)/api/health")
        $request.Host = "localhost:$($Config.port)"
        $request.Proxy = $null
        $request.Timeout = 15000
        $request.ReadWriteTimeout = 15000
        $response = $request.GetResponse()
        $health = (New-Object IO.StreamReader($response.GetResponseStream())).ReadToEnd() | ConvertFrom-Json
        return ($health.database -eq "ok" -and $health.frontend -eq $true)
    } catch { return $false }
    finally { if ($response) { $response.Close() } }
}

function Get-ShopProcess($Config) {
    # The file stays behind after a power cut, so the process it names must still be Python.
    try { $id = (Get-Content -LiteralPath "$($Config.database).runtime.json" -Raw | ConvertFrom-Json).pid } catch { return $null }
    Get-Process -Id $id -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -like "python*" }
}

function Start-Shop($Config, [string]$DataDir) {
    if (Test-Shop $Config) { return }
    Set-ShopEnvironment $Config $DataDir
    $errors = Join-Path $DataDir "logs\startup-error.log"
    $process = $null
    if (-not (Get-ShopProcess $Config)) {
        $process = Start-Process -FilePath $VenvPython -ArgumentList "tools\local_production.py", "start" -WorkingDirectory $Repo -WindowStyle Hidden -RedirectStandardError $errors -PassThru
    }
    $deadline = (Get-Date).AddMinutes(2)
    while ((Get-Date) -lt $deadline) {
        if (Test-Shop $Config) { return }
        if ($process -and $process.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }
    $detail = (Get-Content -LiteralPath $errors -Tail 3 -ErrorAction SilentlyContinue) -join " "
    if (-not $detail) { $detail = "It did not answer within 2 minutes." }
    throw "The store did not start. $detail See $errors"
}

function Stop-Shop($Config, [string]$DataDir) {
    $process = Get-ShopProcess $Config
    if (-not $process) { return }
    Set-ShopEnvironment $Config $DataDir
    Invoke-Step "Stopping the store" { & $VenvPython (Join-Path $Repo "tools\local_production.py") stop }
    $deadline = (Get-Date).AddSeconds(90)
    while (Get-Process -Id $process.Id -ErrorAction SilentlyContinue) {
        if ((Get-Date) -gt $deadline) { throw "The store is still running." }
        Start-Sleep -Milliseconds 300
    }
}
