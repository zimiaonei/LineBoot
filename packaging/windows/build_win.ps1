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

Write-Output '== Verifying embedded application icon =='
& $PyExe -c "import pefile; from pathlib import Path; pe = pefile.PE(r'$ExePath'); rsrc = {e.id: e for e in pe.DIRECTORY_ENTRY_RESOURCE.entries if e.id is not None}; assert 14 in rsrc and 3 in rsrc, f'Missing icon resources: {list(rsrc.keys())}'; blobs = [pe.get_data(sub.data.struct.OffsetToData, sub.data.struct.Size) for ie in rsrc[3].directory.entries for sub in ie.directory.entries]; assert len(blobs) >= 9, f'Expected >=9 embedded icons, got {len(blobs)}'; png256 = Path(r'$Root\packaging\icons\hicolor\256x256\apps\lineboot.png').read_bytes(); assert any(b == png256 for b in blobs), 'Embedded 256x256 PNG does not match lineboot.png'; print(f'Embedded icon OK: {len(blobs)} icon images (256x256 PNG verified)')"
if ($LASTEXITCODE -ne 0) {
    throw "Embedded icon verification failed with exit code $LASTEXITCODE"
}

Write-Output '== Verifying bundled offline Ventoy (Windows) =='
$PyExe = Join-Path $Root '.venv\Scripts\python.exe'
$InternalDir = Join-Path $Root 'dist\LineBoot\_internal'
& $PyExe -c "import sys; from pathlib import Path; sys.path.insert(0, r'$Root\src'); from lineboot.core.ventoy_provider import find_ventoy_bundle; b = find_ventoy_bundle(app_dir=Path(r'$InternalDir')); assert b is not None and b.has_windows_cli, f'Missing Windows Ventoy bundle: {b}'; print(f'Bundled Ventoy OK: v{b.version} @ {b.root_dir}')"
if ($LASTEXITCODE -ne 0) {
    throw "Bundled Ventoy verification failed with exit code $LASTEXITCODE"
}

Write-Output '== Creating portable zip archive =='
$ZipPath = Join-Path $Root 'dist\LineBoot-0.2.2-win64-portable.zip'
& $PyExe -c "import zipfile; from pathlib import Path; src = Path(r'$Root\dist\LineBoot'); out = Path(r'$ZipPath'); out.unlink(missing_ok=True); zf = zipfile.ZipFile(str(out), 'w', zipfile.ZIP_DEFLATED, compresslevel=6); [zf.write(str(p), arcname=(Path('LineBoot') / p.relative_to(src)).as_posix()) for p in sorted(src.rglob('*')) if p.is_file()]; zf.close(); print(f'Zip created: {out} ({out.stat().st_size / (1024*1024):.1f} MB)')"
if ($LASTEXITCODE -ne 0) {
    throw "Portable zip creation failed with exit code $LASTEXITCODE"
}

$SizeMb = (Get-ChildItem (Join-Path $Root 'dist\LineBoot') -Recurse | Measure-Object -Property Length -Sum).Sum / 1MB
$ZipMb = (Get-Item $ZipPath).Length / 1MB
Write-Output ("== Done: {0} ({1:N1} MB folder, {2:N1} MB zip) ==" -f $ExePath, $SizeMb, $ZipMb)
