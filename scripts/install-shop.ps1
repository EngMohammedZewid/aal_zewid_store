<#
Installs the store on the shop PC. Safe to run again: it never replaces an existing shop database.

  powershell -ExecutionPolicy Bypass -File scripts\install-shop.ps1 -SourceDatabase E:\store.db -ExtraBackupDir E:\StoreBackups

-SourceDatabase   Database to copy the first time. Without it an empty one is created and two passwords are asked for.
-ExtraBackupDir   Second backup place, such as a USB drive.
#>
param(
    [string]$DataDir = "C:\StoreData",
    [string]$SourceDatabase = "",
    [string]$ExtraBackupDir = "",
    [ValidateRange(1024, 65535)][int]$Port = 8070,
    [string]$ShortcutDir = [Environment]::GetFolderPath("Desktop"),
    [switch]$NoStart
)
. (Join-Path $PSScriptRoot "shop-common.ps1")

function Assert-Version([string]$Name, [string]$Text, [version]$Minimum, [string]$Winget) {
    if ($Text -notmatch "(\d+\.\d+(\.\d+)?)" -or [version]$Matches[1] -lt $Minimum) {
        throw "$Name $Minimum or newer is needed. Install it with: winget install $Winget  Then open a new window and run this again."
    }
    Write-Host "- $Name $($Matches[1])"
}

function Read-Password([string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}

function New-Shortcut([string]$Name, [string]$Script, [int]$WindowStyle, [string]$Extra) {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $ShortcutDir "$Name.lnk"))
    $link.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $link.Arguments = "-NoProfile -ExecutionPolicy Bypass $Extra -File `"$(Join-Path $PSScriptRoot $Script)`" -DataDir `"$DataDir`""
    $link.WorkingDirectory = $Repo
    $link.WindowStyle = $WindowStyle
    $link.Save()
}

function Get-Output([scriptblock]$Command) { try { [string](& $Command) } catch { "" } }

$DataDir = [IO.Path]::GetFullPath($DataDir)
if ($DataDir.TrimEnd("\") -eq $Repo -or $DataDir.StartsWith("$Repo\", [StringComparison]::OrdinalIgnoreCase)) {
    throw "DataDir must be outside the program folder."
}
Write-Host "Checking the needed programs"
Assert-Version "Python" (Get-Output { python --version }) "3.10" "Python.Python.3.13"
Assert-Version "Node.js" (Get-Output { node --version }) "18.0" "OpenJS.NodeJS.LTS"
Assert-Version "Git" (Get-Output { git --version }) "2.0" "Git.Git"

Write-Host "Installing the program"
if (-not (Test-Path -LiteralPath $VenvPython)) { Invoke-Step "Python environment" { python -m venv (Join-Path $Repo ".venv") } }
Install-Packages
Build-Screens -Packages

Write-Host "Preparing the data in $DataDir"
foreach ($folder in $DataDir, "$DataDir\backups", "$DataDir\logs") { New-Item -ItemType Directory -Force -Path $folder | Out-Null }
$database = Join-Path $DataDir "store.db"
$arguments = @("prepare", $database)
if ($SourceDatabase) { $arguments += @("--from", $SourceDatabase) }
elseif (-not (Test-Path -LiteralPath $database)) {
    Write-Host "  Choose two different passwords, at least 12 characters each."
    if (-not $env:STORE_MANAGER_PASSWORD) { $env:STORE_MANAGER_PASSWORD = Read-Password "  Password for manager" }
    if (-not $env:STORE_CASHIER_PASSWORD) { $env:STORE_CASHIER_PASSWORD = Read-Password "  Password for cashier" }
}
try { Invoke-Step "Shop database" { & $VenvPython (Join-Path $Repo "tools\shop_setup.py") @arguments } }
finally { Remove-Item Env:STORE_MANAGER_PASSWORD, Env:STORE_CASHIER_PASSWORD -ErrorAction SilentlyContinue }

$config = [pscustomobject]@{ database = $database; port = $Port; extra_backup_dir = $ExtraBackupDir }
[IO.File]::WriteAllText((Join-Path $DataDir "shop.json"), ($config | ConvertTo-Json))
New-Shortcut "Zewid Store" "start-shop.ps1" 7 "-WindowStyle Hidden"
New-Shortcut "Update Zewid Store" "update-shop.ps1" 1 "-NoExit"

if (-not $NoStart) {
    Start-Shop $config $DataDir
    Start-Process "http://localhost:$Port"
}
Write-Host "Done. Open the store any time from the 'Zewid Store' shortcut."
