$ErrorActionPreference = 'Stop'

$Repo = 'hathai2k2/mausshot'
$ApiUrl = "https://api.github.com/repos/$Repo/releases/latest"
$InstallDir = Join-Path $env:LOCALAPPDATA 'Programs\MausShot'
$TempZip = Join-Path $env:TEMP 'mausshot-windows-x64.zip'

Write-Host '==> Checking latest MausShot release...'
$Release = Invoke-RestMethod -Uri $ApiUrl -Headers @{ 'User-Agent' = 'MausShot-Setup' }
$Asset = $Release.assets | Where-Object { $_.name -like '*-windows-x64.zip' } | Select-Object -First 1
if (-not $Asset) {
    throw 'Windows release asset not found.'
}

Write-Host "==> Downloading $($Asset.name)..."
Invoke-WebRequest -Uri $Asset.browser_download_url -OutFile $TempZip

Get-Process -Name 'MausShot' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

if (Test-Path $InstallDir) {
    Remove-Item -Path $InstallDir -Recurse -Force
}
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
Expand-Archive -Path $TempZip -DestinationPath $InstallDir -Force
Remove-Item -Path $TempZip -Force -ErrorAction SilentlyContinue

$ExePath = Join-Path $InstallDir 'MausShot.exe'
if (-not (Test-Path $ExePath)) {
    throw "MausShot.exe missing after extraction in $InstallDir"
}

$WshShell = New-Object -ComObject WScript.Shell
$StartMenuShortcut = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\MausShot.lnk'
$DesktopShortcut = Join-Path $env:USERPROFILE 'Desktop\MausShot.lnk'

foreach ($ShortcutPath in @($StartMenuShortcut, $DesktopShortcut)) {
    $Sc = $WshShell.CreateShortcut($ShortcutPath)
    $Sc.TargetPath = $ExePath
    $Sc.WorkingDirectory = $InstallDir
    $Sc.Description = 'MausShot Screenshot Tool'
    $Sc.Save()
}

$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
Set-ItemProperty -Path $RunKey -Name 'MausShot' -Value "`"$ExePath`" --tray"

Write-Host '==> Launching MausShot in System Tray...'
Start-Process -FilePath $ExePath -ArgumentList '--tray'
Write-Host "Done! Installed at $ExePath (Auto-start enabled; press PrtSc or Ctrl+Alt+S)."
