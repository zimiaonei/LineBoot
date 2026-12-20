$ErrorActionPreference = 'Stop'
$Root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $Root

$PyInstaller = Join-Path $Root '.venv\Scripts\pyinstaller.exe'
if (-not (Test-Path $PyInstaller)) {
    throw "PyInstaller not found at $PyInstaller"
}

Write-Output '== Building LineBoot Windows portable bundle =='
& $PyInstaller --noconfirm --clean (Join-Path $Root 'packaging\windows\lineboot.spec')
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$ExePath = Join-Path $Root 'dist\LineBoot\LineBoot.exe'
if (-not (Test-Path $ExePath)) {
    throw "Expected output binary missing: $ExePath"
}

Write-Output '== Checking embedded UAC manifest =='
$PyExe = Join-Path $Root '.venv\Scripts\python.exe'
& $PyExe -c "import pefile; pe = pefile.PE(r'$ExePath'); raw = b''; [None for e in getattr(pe, 'DIRECTORY_ENTRY_RESOURCE', type('',(),{'entries':[]})()).entries]; data = open(r'$ExePath','rb').read(); print('UAC requireAdministrator present:', b'requireAdministrator' in data)"

$SizeMb = (Get-ChildItem (Join-Path $Root 'dist\LineBoot') -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB
Write-Output ("== Done: {0} ({1:N1} MB total) ==" -f $ExePath, $SizeMb)
