# Puts the sim launcher on the desktop: a "Golf Sim" shortcut that asks Play or Range, then
# starts everything (launcher.py). Run once, from this folder:
#
#     powershell -ExecutionPolicy Bypass -File install_launcher.ps1
#
# The old "Start Sim" shortcut is left where it is; delete it once the launcher works for you.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$py = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command pyw.exe -ErrorAction SilentlyContinue }
if (-not $py) { throw "Can't find pythonw.exe or pyw.exe: is Python on PATH?" }

$desktop = [Environment]::GetFolderPath("Desktop")
$link = Join-Path $desktop "Golf Sim.lnk"
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($link)
$s.TargetPath = $py.Source
$s.Arguments = '"' + (Join-Path $here "launcher.py") + '"'
$s.WorkingDirectory = $here
$s.IconLocation = (Join-Path $here "web\launcher.ico") + ",0"
$s.Description = "Golf Sim: choose Play or Range, then start everything"
$s.Save()
Write-Host "Made $link"
Write-Host "Screens: python launcher.py --list-displays   (or the Screens button in the launcher)"
