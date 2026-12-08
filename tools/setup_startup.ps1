# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

param(
    [switch]$Uninstall,
    [switch]$Status
)

$StartupFolder = [System.IO.Path]::Combine($env:APPDATA, "Microsoft\Windows\Start Menu\Programs\Startup")
$ShortcutPath = Join-Path $StartupFolder "Nicotine+ Cloud.lnk"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ExePath = Join-Path $RepoRoot "Nicotine+.exe"

if (-not (Test-Path $ExePath)) {
    $ExePath = Join-Path $RepoRoot "nicotine.exe"
}

if ($Status) {
    if (Test-Path $ShortcutPath) {
        Write-Host "Nicotine+ Cloud startup shortcut is currently ENABLED:" -ForegroundColor Green
        Write-Host "  Shortcut: $ShortcutPath"
        $WshShell = New-Object -ComObject WScript.Shell
        $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
        Write-Host "  Target:   $($Shortcut.TargetPath) $($Shortcut.Arguments)"
    } else {
        Write-Host "Nicotine+ Cloud startup shortcut is currently DISABLED." -ForegroundColor Yellow
    }
    return
}

if ($Uninstall) {
    if (Test-Path $ShortcutPath) {
        Remove-Item $ShortcutPath -Force
        Write-Host "Successfully removed Nicotine+ Cloud startup shortcut." -ForegroundColor Green
    } else {
        Write-Host "No startup shortcut was found to remove." -ForegroundColor Yellow
    }
    return
}

if (-not (Test-Path $ExePath)) {
    Write-Error "Nicotine binary not found at $ExePath. Please run build_binary.bat first."
    exit 1
}

# Install shortcut
$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $ExePath
$Shortcut.Arguments = "-s"
$Shortcut.WorkingDirectory = $RepoRoot
$Shortcut.IconLocation = "$ExePath,0"
$Shortcut.Description = "Nicotine+ Cloud Soulseek Client"
$Shortcut.Save()

Write-Host "Successfully installed Nicotine+ Cloud startup shortcut:" -ForegroundColor Green
Write-Host "  Shortcut: $ShortcutPath"
Write-Host "  Target:   $ExePath -s"
Write-Host "Nicotine+ will now launch in the background at Windows startup."
