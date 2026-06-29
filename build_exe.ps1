$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# OneClickBackup build script (Windows PowerShell)
# Output: .\dist\OneClickBackup.exe

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

$appName = 'OneClickBackup'
$entry = 'app_jobs.py'
$icon = ''  # optional: set .ico path like '.\app.ico'

function Test-PythonImport {
  param([Parameter(Mandatory = $true)][string]$ModuleName)
  # Stop 模式下 python 的 import 失败会往 stderr 打 Traceback，会被当成终止性错误
  $oldEap = $ErrorActionPreference
  $ErrorActionPreference = 'SilentlyContinue'
  try {
    & python -c "import $($ModuleName)" 1>$null 2>$null
    return ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $oldEap
  }
}

function Ensure-PyInstaller {
  if (Test-PythonImport -ModuleName 'PyInstaller') { return }
  Write-Host 'PyInstaller not found, installing...'
  python -m pip install -U pyinstaller
  if ($LASTEXITCODE -ne 0) { throw 'Failed to install pyinstaller (pip error).' }
  if (-not (Test-PythonImport -ModuleName 'PyInstaller')) {
    throw 'PyInstaller install finished but import still fails.'
  }
}

function Ensure-TkinterDnD2 {
  if (Test-PythonImport -ModuleName 'tkinterdnd2') { return }
  Write-Host 'tkinterdnd2 not found, installing...'
  python -m pip install -U tkinterdnd2
  if ($LASTEXITCODE -ne 0) { throw 'Failed to install tkinterdnd2 (pip error).' }
  if (-not (Test-PythonImport -ModuleName 'tkinterdnd2')) {
    throw 'tkinterdnd2 install finished but import still fails.'
  }
}

if (-not (Test-Path $entry)) {
  throw ("Entry file not found: {0}" -f $entry)
}

Ensure-PyInstaller
Ensure-TkinterDnD2

# Clean old outputs
if (Test-Path '.\build') { Remove-Item -LiteralPath '.\build' -Recurse -Force }
if (Test-Path '.\dist') { Remove-Item -LiteralPath '.\dist' -Recurse -Force }
$specPath = ('.\{0}.spec' -f $appName)
if (Test-Path $specPath) { Remove-Item -LiteralPath $specPath -Force }

$pyArgs = @(
  '-F'
  '-w'
  '-n', $appName
  '--hidden-import', 'tkinterdnd2'
)

if ($icon -and (Test-Path $icon)) {
  $pyArgs += @('-i', $icon)
}

$pyArgs += @($entry)

Write-Host ("Running: python -m PyInstaller {0}" -f ($pyArgs -join ' '))
python -m PyInstaller @pyArgs
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }

Write-Host ''
$exePath = Join-Path -Path (Join-Path -Path $scriptDir -ChildPath "dist") -ChildPath ("{0}.exe" -f $appName)
if (-not (Test-Path $exePath)) { throw ("Build finished but EXE not found: {0}" -f $exePath) }
Write-Host ("Done. EXE: {0}" -f $exePath)

