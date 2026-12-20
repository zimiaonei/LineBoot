from __future__ import annotations

"""Download, strictly SHA-256 verify, and extract official Ventoy offline bundles."""

import argparse
import hashlib
import os
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Tuple

VERSION = "1.1.19"
BASE_URL = f"https://github.com/ventoy/Ventoy/releases/download/v{VERSION}"

# Checksums copied from official https://github.com/ventoy/Ventoy/releases/download/v1.1.19/sha256.txt
ARTIFACTS: Dict[str, Tuple[str, str]] = {
    "windows": (
        f"ventoy-{VERSION}-windows.zip",
        "08c5b2ffabcb81da89eb24fc3607842cb58ada3ee67579f16682208aef685b00",
    ),
    "linux": (
        f"ventoy-{VERSION}-linux.tar.gz",
        "7eaa775fc5ecaef75ee81b5f0e98c976560db8e1d4032190ea8d70144da1e4a9",
    ),
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _is_safe_member_path(dest_root: Path, member_name: str) -> bool:
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in parts):
        return False
    t_norm = os.path.normcase(str((dest_root / norm).resolve()))
    r_norm = os.path.normcase(str(dest_root.resolve()))
    try:
        return os.path.commonpath([r_norm, t_norm]) == r_norm
    except ValueError:
        return False


def _download_with_verify(filename: str, expected_sha256: str, archives_dir: Path) -> Path:
    archives_dir.mkdir(parents=True, exist_ok=True)
    dest = archives_dir / filename
    if dest.exists():
        actual = _sha256_file(dest)
        if actual == expected_sha256.lower():
            print(f"[OK] Cached archive verified: {filename} ({dest.stat().st_size} bytes)")
            return dest
        print(f"[WARN] Cached checksum mismatch for {filename} ({actual}), re-downloading...")
        dest.unlink()

    url = f"{BASE_URL}/{filename}"
    tmp_path = archives_dir / f"{filename}.part"
    if tmp_path.exists():
        tmp_path.unlink()

    print(f"[DL] {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "LineBoot-Ventoy-Fetcher/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp_path.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)

    actual = _sha256_file(tmp_path)
    if actual != expected_sha256.lower():
        tmp_path.unlink()
        raise RuntimeError(
            f"SHA-256 mismatch for {filename}: expected {expected_sha256}, got {actual}"
        )

    tmp_path.replace(dest)
    print(f"[OK] Downloaded & verified: {filename} ({dest.stat().st_size} bytes, sha256={actual[:16]}...)")
    return dest


def _extract_windows_zip(archive: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(archive), "r") as zf:
        for member in zf.namelist():
            if not _is_safe_member_path(dest_dir, member):
                raise ValueError(f"Unsafe path in zip: {member!r}")
        zf.extractall(str(dest_dir))


def _extract_linux_targz(archive: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(str(archive), "r:*") as tf:
        for member in tf.getmembers():
            if not _is_safe_member_path(dest_dir, member.name):
                raise ValueError(f"Unsafe path in tar.gz: {member.name!r}")
            if member.issym() or member.islnk():
                continue
            if sys.version_info >= (3, 12):
                tf.extract(member, str(dest_dir), filter="data")
            else:
                tf.extract(member, str(dest_dir))


def fetch_all(project_root: Path) -> int:
    vendor_root = project_root / "vendor" / "ventoy"
    archives_dir = vendor_root / "archives"

    win_name, win_sha = ARTIFACTS["windows"]
    linux_name, linux_sha = ARTIFACTS["linux"]

    win_archive = _download_with_verify(win_name, win_sha, archives_dir)
    linux_archive = _download_with_verify(linux_name, linux_sha, archives_dir)

    win_dest = vendor_root / "windows"
    linux_dest = vendor_root / "linux"
    _extract_windows_zip(win_archive, win_dest)
    _extract_linux_targz(linux_archive, linux_dest)

    # Verify via lineboot.core.ventoy_provider
    src_dir = project_root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from lineboot.core.ventoy_provider import _probe_bundle_dir

    win_bundle = _probe_bundle_dir(vendor_root, prefer_platform="windows")
    linux_bundle = _probe_bundle_dir(vendor_root, prefer_platform="linux")
    if win_bundle is None or not win_bundle.has_windows_cli:
        raise RuntimeError("Extracted Windows Ventoy bundle missing Ventoy2Disk.exe")
    if linux_bundle is None or not linux_bundle.has_linux_script:
        raise RuntimeError("Extracted Linux Ventoy bundle missing Ventoy2Disk.sh")
    if not (linux_bundle.boot_img and linux_bundle.core_img_xz and linux_bundle.disk_img_xz):
        raise RuntimeError("Extracted Linux Ventoy bundle missing native boot/ventoy images")

    print(f"[VERIFIED] Windows: v{win_bundle.version} @ {win_bundle.root_dir}")
    print(f"[VERIFIED] Linux:   v{linux_bundle.version} @ {linux_bundle.root_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=f"Fetch official Ventoy v{VERSION} offline bundles")
    parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    return fetch_all(root)


if __name__ == "__main__":
    raise SystemExit(main())
