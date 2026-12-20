from __future__ import annotations

import json
import os
import shutil
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class VentoyBundle:
    root_dir: Path
    version: str
    has_windows_cli: bool
    has_linux_script: bool
    boot_img: Optional[Path]
    core_img_xz: Optional[Path]
    disk_img_xz: Optional[Path]


def _default_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", str(Path.home())))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / "lineboot" / "config.json"


def _default_cache_dir() -> Path:
    return _default_config_path().parent / "ventoy_cache"


def load_app_config(config_path: Optional[Path] = None) -> Dict:
    path = Path(config_path) if config_path else _default_config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_app_config(cfg: Dict, config_path: Optional[Path] = None) -> None:
    path = Path(config_path) if config_path else _default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _expand_root(d: Path) -> List[Path]:
    cands = [d]
    try:
        children = sorted(
            [c for c in d.iterdir() if c.is_dir() and "ventoy" in c.name.lower()],
            key=lambda p: p.name.lower(),
        )
        cands.extend(children)
    except OSError:
        pass
    return cands


def _probe_bundle_dir(root: Path, prefer_platform: Optional[str] = None) -> Optional[VentoyBundle]:
    if not root.exists() or not root.is_dir():
        return None
    if prefer_platform is None:
        prefer_platform = "windows" if os.name == "nt" else "linux"

    if prefer_platform == "windows":
        raw_cands = _expand_root(root / "windows") + _expand_root(root) + _expand_root(root / "linux")
    else:
        raw_cands = _expand_root(root / "linux") + _expand_root(root) + _expand_root(root / "windows")

    candidates: List[Path] = []
    seen = set()
    for c in raw_cands:
        key = os.path.normcase(str(c))
        if key not in seen and c.exists() and c.is_dir():
            seen.add(key)
            candidates.append(c)

    first_valid: Optional[VentoyBundle] = None
    for cand in candidates:
        win_cli = cand / "Ventoy2Disk.exe"
        linux_sh = cand / "Ventoy2Disk.sh"
        boot_img = cand / "boot" / "boot.img"
        core_xz = cand / "boot" / "core.img.xz"
        disk_xz = cand / "ventoy" / "ventoy.disk.img.xz"
        ver_file = cand / "ventoy" / "version"

        has_win = win_cli.exists()
        has_linux = linux_sh.exists()
        has_native_imgs = boot_img.exists() and core_xz.exists() and disk_xz.exists()
        if not (has_win or has_linux or has_native_imgs):
            continue

        version = "unknown"
        if ver_file.exists():
            try:
                version = ver_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[0]
            except Exception:
                version = "unknown"
        elif cand.name.lower().startswith("ventoy-"):
            version = cand.name[7:] or "unknown"

        bundle = VentoyBundle(
            root_dir=cand.resolve(),
            version=version,
            has_windows_cli=has_win,
            has_linux_script=has_linux,
            boot_img=boot_img.resolve() if boot_img.exists() else None,
            core_img_xz=core_xz.resolve() if core_xz.exists() else None,
            disk_img_xz=disk_xz.resolve() if disk_xz.exists() else None,
        )
        if first_valid is None:
            first_valid = bundle
        if prefer_platform == "windows" and has_win:
            return bundle
        if prefer_platform == "linux" and (has_linux or has_native_imgs):
            return bundle
    return first_valid


def _default_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def find_ventoy_bundle(
    app_dir: Optional[Path] = None,
    config_path: Optional[Path] = None,
) -> Optional[VentoyBundle]:
    cfg = load_app_config(config_path)

    search_roots: List[Path] = []
    configured = cfg.get("ventoy_dir")
    if configured:
        search_roots.append(Path(configured))

    if app_dir is not None:
        search_roots.append(Path(app_dir) / "vendor" / "ventoy")
    else:
        search_roots.append(_default_app_dir() / "vendor" / "ventoy")
        meipass = getattr(sys, "_MEIPASS", None)
        if getattr(sys, "frozen", False) and meipass:
            search_roots.append(Path(meipass) / "vendor" / "ventoy")
        search_roots.append(Path(__file__).resolve().parents[2] / "vendor" / "ventoy")
        search_roots.append(_default_cache_dir())

    for root in search_roots:
        bundle = _probe_bundle_dir(root)
        if bundle is not None:
            return bundle
    return None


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


def import_local_ventoy_source(source: Path, cache_dir: Optional[Path] = None) -> VentoyBundle:
    """Import Ventoy from a local directory, .zip, or .tar.gz/.tgz archive."""
    src = Path(source)
    if not src.exists():
        raise FileNotFoundError(f"Ventoy source not found: {src}")

    if src.is_dir():
        bundle = _probe_bundle_dir(src)
        if bundle is None:
            raise ValueError("所选目录不是有效的 Ventoy 核心包（缺少 Ventoy2Disk 或 boot/ventoy 文件）")
        return bundle

    target_root = Path(cache_dir) if cache_dir else _default_cache_dir()
    if target_root.exists():
        shutil.rmtree(target_root)
    target_root.mkdir(parents=True, exist_ok=True)

    lower_name = src.name.lower()
    if lower_name.endswith(".zip"):
        with zipfile.ZipFile(str(src), "r") as zf:
            for member in zf.namelist():
                if not _is_safe_member_path(target_root, member):
                    raise ValueError(f"Unsafe path in Ventoy zip: {member!r}")
            zf.extractall(str(target_root))
    elif lower_name.endswith(".tar.gz") or lower_name.endswith(".tgz") or lower_name.endswith(".tar"):
        with tarfile.open(str(src), "r:*") as tf:
            for member in tf.getmembers():
                if not _is_safe_member_path(target_root, member.name):
                    raise ValueError(f"Unsafe path in Ventoy archive: {member.name!r}")
                if member.issym() or member.islnk():
                    continue
                if sys.version_info >= (3, 12):
                    tf.extract(member, str(target_root), filter="data")
                else:
                    tf.extract(member, str(target_root))
    else:
        raise ValueError("仅支持 Ventoy 解压目录、.zip 或 .tar.gz/.tgz 压缩包")

    bundle = _probe_bundle_dir(target_root)
    if bundle is None:
        raise ValueError("压缩包内未找到有效的 Ventoy 核心文件")
    return bundle
