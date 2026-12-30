# Starts the store if it is not running, then opens it in the browser.
param([string]$DataDir = "C:\StoreData", [switch]$NoBrowser, [switch]$NoDialog)
try {
    . (Join-Path $PSScriptRoot "shop-common.ps1")
    $config = Read-ShopConfig $DataDir
    Start-Shop $config $DataDir
    if (-not $NoBrowser) { Start-Process "http://localhost:$($config.port)" }
} catch {
    if ($NoDialog) { Write-Host $_.Exception.Message }
    else {
        Add-Type -AssemblyName System.Windows.Forms
        [void][Windows.Forms.MessageBox]::Show($_.Exception.Message, "Zewid Store")
    }
    exit 1
}
