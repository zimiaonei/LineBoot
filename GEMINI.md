# GEMINI.md — LineBoot

## Project Overview
Minimalist line-art cross-platform GPT USB creator & batch cloner (Windows 10/11 x86_64 + Linux x86_64 / ARM64 / LoongArch64).

## Critical Constraints
- **Python 3.8 syntax floor:** Every `.py` file starts with `from __future__ import annotations`. No `str.removeprefix`/`removesuffix`, no `match/case`, no runtime `X | Y` unions outside postponed annotations.
- **Qt5/Qt6 portable subset:** Never import `PySide6`, `PyQt6`, or `PyQt5` directly outside `src/lineboot/ui/qt_compat.py`.
- **Safe testing:** All automated tests MUST run exclusively against `MockDiskBackend` and synthetic fixtures — zero touch on real physical disks.
- **GPT-only & original signed EFI:** No MBR/PMON paths; preserve each ISO's original `BOOT*.EFI` binaries.
- **Environment:** Use `.venv\Scripts\python.exe` (Python 3.12 created with `uv venv --python 3.12`), NOT system Python 3.14/3.15.

## Common Commands (PowerShell 5.1)
- Test: `$env:QT_QPA_PLATFORM='offscreen'; .venv\Scripts\pytest.exe -v`
- Run mock GUI: `.venv\Scripts\python.exe -m lineboot --mock`
- Build Linux `.deb`: `.venv\Scripts\python.exe packaging/linux/build_deb.py`
- Build Windows portable: `powershell -ExecutionPolicy Bypass -File packaging\windows\build_win.ps1`

## Spec & Plan
- Design spec: `docs/superpowers/specs/2026-12-20-lineboot-design.md`
- Implementation plan: `docs/superpowers/plans/2026-12-20-lineboot.md`
