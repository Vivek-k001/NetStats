<#
.SYNOPSIS
    Build standalone NetStats.exe and NetStats-Setup.exe installer with PyInstaller.
#>
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment in .venv..."
    python -m venv .venv
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r requirements-dev.txt
}

New-Item -ItemType Directory -Force -Path (Join-Path $ProjectRoot "build") | Out-Null
$IconPath = Join-Path $ProjectRoot "build\netstats.ico"

Write-Host "Generating application icon..."
& $VenvPython -c "from netstats.tray import create_app_icon_image; img = create_app_icon_image(128); img.save(r'$IconPath', format='ICO', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128)])"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$ExePath = Join-Path $ProjectRoot "dist\NetStats.exe"
$SetupPath = Join-Path $ProjectRoot "dist\NetStats-Setup.exe"

foreach ($Target in @($ExePath, $SetupPath)) {
    $ProcName = [System.IO.Path]::GetFileNameWithoutExtension($Target)
    $Running = Get-Process -Name $ProcName -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $Target }
    if ($Running) {
        Write-Host "Stopping running $ProcName.exe instance before rebuilding..."
        $Running | Stop-Process -Force
        Start-Sleep -Milliseconds 400
    }
}

Write-Host "Building NetStats.exe..."
& $VenvPython -m PyInstaller --noconfirm --clean netstats.spec
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (-not (Test-Path $ExePath)) {
    Write-Error "Expected executable not found at $ExePath"
    exit 1
}

Write-Host "Building NetStats-Setup.exe installer..."
& $VenvPython -m PyInstaller --noconfirm --clean installer.spec
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (Test-Path $SetupPath) {
    $ExeMB = [math]::Round((Get-Item $ExePath).Length / 1MB, 2)
    $SetupMB = [math]::Round((Get-Item $SetupPath).Length / 1MB, 2)
    Write-Host "Build succeeded:"
    Write-Host "  App:       $ExePath ($ExeMB MB)"
    Write-Host "  Installer: $SetupPath ($SetupMB MB)"
} else {
    Write-Error "Expected installer not found at $SetupPath"
    exit 1
}
