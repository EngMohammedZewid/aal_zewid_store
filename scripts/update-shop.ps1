<#
Updates the store on the shop PC: backup, stop, download, build, start.
If any step fails, the previous version is put back and started again. Run it after closing time.
#>
param([string]$DataDir = "C:\StoreData")
. (Join-Path $PSScriptRoot "shop-common.ps1")

function Get-Git { $text = & git -C $Repo @args; if ($LASTEXITCODE -ne 0) { throw "git $args failed." }; $text }
function Test-Changed([string]$From, [string]$Path) { [bool](Get-Git diff --name-only $From HEAD "--" $Path) }

$config = Read-ShopConfig $DataDir
if (Get-Git status --porcelain --untracked-files=no) { throw "Program files were edited on this PC. Undo those edits first; changes belong on the development PC." }
Write-Host "Looking for an update"
Get-Git fetch --quiet origin | Out-Null
$old = Get-Git rev-parse HEAD
$new = Get-Git rev-parse "@{upstream}"
if ($old -eq $new) {
    Start-Shop $config $DataDir
    Write-Host "Already up to date."
    exit 0
}

Stop-Shop $config $DataDir
$backups = Join-Path $DataDir "backups"
Invoke-Step "Backup before the update" { & $VenvPython (Join-Path $Repo "tools\shop_setup.py") backup $config.database (Join-Path $backups "before_update_$(Get-Date -Format yyyyMMdd_HHmmss).db") }
Get-ChildItem -LiteralPath $backups -Filter "before_update_*.db" | Sort-Object Name -Descending | Select-Object -Skip 10 | Remove-Item -Force

try {
    Get-Git merge --ff-only --quiet $new | Out-Host
    if (Test-Changed $old "requirements-runtime.txt") { Install-Packages }
    Build-Screens -Packages:(Test-Changed $old "frontend/package-lock.json")
    Start-Shop $config $DataDir
} catch {
    Write-Host "The update failed: $($_.Exception.Message)"
    Write-Host "Putting the previous version back"
    # Safe: the check above found no edits in the program files, and shop data is outside this folder.
    Get-Git reset --hard --quiet $old | Out-Host
    Install-Packages
    Build-Screens -Packages
    Start-Shop $config $DataDir
    Write-Host "The previous version is running. Shop data was not changed."
    exit 1
}
Write-Host "Updated:"
Get-Git log --oneline --no-merges "$old..$new" | Out-Host
