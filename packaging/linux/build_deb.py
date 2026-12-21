from __future__ import annotations

"""Pure-Python Debian .deb builder (works identically on Windows & Linux without dpkg-deb)."""

import gzip
import importlib.util
import io
import os
import tarfile
import time
from pathlib import Path
from typing import Optional, Tuple

PACKAGE = "lineboot"
VERSION = "0.2.2"
ARCH = "all"


def _ar_member(name: str, data: bytes, mtime: int) -> bytes:
    header = (
        f"{name:<16}"
        f"{mtime:<12}"
        f"{0:<6}"
        f"{0:<6}"
        f"{'100644':<8}"
        f"{len(data):<10}"
        "`\n"
    ).encode("ascii")
    assert len(header) == 60
    pad = b"\n" if len(data) % 2 == 1 else b""
    return header + data + pad


def _add_bytes_to_tar(tf: tarfile.TarFile, arcname: str, data: bytes, mode: int, mtime: int) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mtime = mtime
    tf.addfile(info, io.BytesIO(data))


def _add_dir_tree(tf: tarfile.TarFile, src_dir: Path, dst_prefix: str, mtime: int) -> None:
    for p in sorted(src_dir.rglob("*")):
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
            continue
        rel = p.relative_to(src_dir).as_posix()
        arc = f"{dst_prefix}/{rel}"
        if p.is_dir():
            info = tarfile.TarInfo(name=arc + "/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = mtime
            tf.addfile(info)
        elif p.is_file():
            raw = p.read_bytes()
            mode = 0o755 if p.suffix == ".sh" else 0o644
            _add_bytes_to_tar(tf, arc, raw, mode=mode, mtime=mtime)


def _gzip_bytes(raw: bytes, mtime: int) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=mtime) as gz:
        gz.write(raw)
    return buf.getvalue()


def _is_safe_tar_path(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return False
    parts = [p for p in norm.split("/") if p]
    return not any(p == ".." for p in parts)


def _clean_tar_rel(name: str) -> str:
    norm = name.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def _is_safe_relative_link_target(linkname: str) -> bool:
    norm = linkname.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return False
    return ".." not in [p for p in norm.split("/") if p]


def _detect_linux_file_mode(path: Path) -> int:
    if path.suffix == ".sh":
        return 0o755
    try:
        with path.open("rb") as fp:
            magic = fp.read(4)
        if magic.startswith(b"#!") or magic == b"\x7fELF":
            return 0o755
    except OSError:
        pass
    return 0o644


def _add_linux_ventoy_to_tar(tf: tarfile.TarFile, project_root: Path, mtime: int) -> Optional[str]:
    """Embed Linux Ventoy into ./usr/lib/lineboot/vendor/ventoy/, preserving POSIX exec modes."""
    vendor_root = project_root / "vendor" / "ventoy"
    dst_base = "./usr/lib/lineboot/vendor/ventoy"

    # Primary path: stream directly from official ventoy-*-linux.tar.gz so POSIX modes & links survive Windows builds.
    archives_dir = vendor_root / "archives"
    if archives_dir.exists():
        matches = sorted(archives_dir.glob("ventoy-*-linux.tar.gz"))
        if matches:
            archive_path = matches[-1]
            with tarfile.open(str(archive_path), "r:*") as src_tf:
                for member in src_tf.getmembers():
                    if not _is_safe_tar_path(member.name):
                        raise ValueError(f"Unsafe path in Linux Ventoy archive: {member.name!r}")
                    rel = _clean_tar_rel(member.name)
                    if not rel or rel.lower().endswith(".exe") or rel.lower().endswith(".dll"):
                        continue
                    arc = f"{dst_base}/{rel}"
                    if member.isdir():
                        info = tarfile.TarInfo(name=arc + "/")
                        info.type = tarfile.DIRTYPE
                        info.mode = member.mode or 0o755
                        info.uid = 0
                        info.gid = 0
                        info.uname = "root"
                        info.gname = "root"
                        info.mtime = member.mtime or mtime
                        tf.addfile(info)
                    elif member.isfile():
                        fobj = src_tf.extractfile(member)
                        if fobj is None:
                            continue
                        data = fobj.read()
                        info = tarfile.TarInfo(name=arc)
                        info.size = len(data)
                        info.mode = member.mode
                        info.uid = 0
                        info.gid = 0
                        info.uname = "root"
                        info.gname = "root"
                        info.mtime = member.mtime or mtime
                        tf.addfile(info, io.BytesIO(data))
                    elif member.issym():
                        if not _is_safe_relative_link_target(member.linkname):
                            continue
                        info = tarfile.TarInfo(name=arc)
                        info.type = tarfile.SYMTYPE
                        info.linkname = member.linkname
                        info.mode = member.mode
                        info.uid = 0
                        info.gid = 0
                        info.uname = "root"
                        info.gname = "root"
                        info.mtime = member.mtime or mtime
                        tf.addfile(info)
                    elif member.islnk():
                        if not _is_safe_tar_path(member.linkname):
                            continue
                        link_rel = _clean_tar_rel(member.linkname)
                        info = tarfile.TarInfo(name=arc)
                        info.type = tarfile.LNKTYPE
                        info.linkname = f"{dst_base}/{link_rel}"
                        info.mode = member.mode
                        info.uid = 0
                        info.gid = 0
                        info.uname = "root"
                        info.gname = "root"
                        info.mtime = member.mtime or mtime
                        tf.addfile(info)
            return f"archive:{archive_path.name}"

    # Fallback path: extracted directory
    linux_dir = vendor_root / "linux"
    if not linux_dir.exists():
        if vendor_root.exists() and (
            (vendor_root / "Ventoy2Disk.sh").exists()
            or any(
                c.is_dir() and (c / "Ventoy2Disk.sh").exists()
                for c in vendor_root.iterdir()
                if c.name.lower() not in ("windows", "archives")
            )
        ):
            linux_dir = vendor_root
        else:
            return None

    for p in sorted(linux_dir.rglob("*")):
        if "__pycache__" in p.parts or p.suffix.lower() in (".exe", ".dll", ".pyc", ".pyo"):
            continue
        rel = p.relative_to(linux_dir).as_posix()
        arc = f"{dst_base}/{rel}"
        if p.is_dir():
            info = tarfile.TarInfo(name=arc + "/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = mtime
            tf.addfile(info)
        elif p.is_file():
            raw = p.read_bytes()
            mode = _detect_linux_file_mode(p)
            _add_bytes_to_tar(tf, arc, raw, mode=mode, mtime=mtime)
    return f"dir:{linux_dir.name}"


def build_deb(project_root: Path, out_dir: Path) -> Path:
    path, _ventoy_src = build_deb_with_info(project_root, out_dir)
    return path


def build_deb_with_info(project_root: Path, out_dir: Path) -> Tuple[Path, Optional[str]]:
    mtime = int(time.time())
    src_pkg = project_root / "src" / "lineboot"
    linux_pkg_dir = project_root / "packaging" / "linux"

    # Locate pure-Python pycdlib for offline air-gapped bundling
    spec = importlib.util.find_spec("pycdlib")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("Cannot locate installed pycdlib package to vendor into .deb")
    pycdlib_dir = Path(list(spec.submodule_search_locations)[0])

    # Build data.tar.gz
    ventoy_embedded: Optional[str] = None
    data_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=data_tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        _add_dir_tree(tf, src_pkg, "./usr/lib/lineboot/lineboot", mtime)
        _add_dir_tree(tf, pycdlib_dir, "./usr/lib/lineboot/vendor/pycdlib", mtime)
        ventoy_embedded = _add_linux_ventoy_to_tar(tf, project_root, mtime)

        exec_sh = (
            "#!/bin/sh\n"
            "export PYTHONPATH=\"/usr/lib/lineboot:/usr/lib/lineboot/vendor:${PYTHONPATH:-}\"\n"
            "exec python3 -m lineboot \"$@\"\n"
        ).encode("utf-8")
        _add_bytes_to_tar(tf, "./usr/lib/lineboot/lineboot-exec.sh", exec_sh, mode=0o755, mtime=mtime)

        launch_raw = (linux_pkg_dir / "lineboot-launch.sh").read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
        _add_bytes_to_tar(tf, "./usr/bin/lineboot", launch_raw, mode=0o755, mtime=mtime)

        desktop_raw = (linux_pkg_dir / "lineboot.desktop").read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
        _add_bytes_to_tar(tf, "./usr/share/applications/lineboot.desktop", desktop_raw, mode=0o644, mtime=mtime)

        icons_root = project_root / "packaging" / "icons"
        svg_path = icons_root / "lineboot.svg"
        if svg_path.exists():
            svg_raw = svg_path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
            _add_bytes_to_tar(tf, "./usr/share/icons/hicolor/scalable/apps/lineboot.svg", svg_raw, mode=0o644, mtime=mtime)
        hicolor_root = icons_root / "hicolor"
        if hicolor_root.exists():
            for sz_dir in sorted(hicolor_root.iterdir()):
                png_file = sz_dir / "apps" / "lineboot.png"
                if sz_dir.is_dir() and png_file.exists():
                    _add_bytes_to_tar(
                        tf,
                        f"./usr/share/icons/hicolor/{sz_dir.name}/apps/lineboot.png",
                        png_file.read_bytes(),
                        mode=0o644,
                        mtime=mtime,
                    )
        pix_256 = hicolor_root / "256x256" / "apps" / "lineboot.png"
        if pix_256.exists():
            _add_bytes_to_tar(tf, "./usr/share/pixmaps/lineboot.png", pix_256.read_bytes(), mode=0o644, mtime=mtime)

        policy_raw = (linux_pkg_dir / "com.lineboot.policy").read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
        _add_bytes_to_tar(
            tf,
            "./usr/share/polkit-1/actions/com.lineboot.policy",
            policy_raw,
            mode=0o644,
            mtime=mtime,
        )

    data_tar_gz = _gzip_bytes(data_tar_buf.getvalue(), mtime)
    installed_kb = max(1, len(data_tar_buf.getvalue()) // 1024)

    control_text = (
        f"Package: {PACKAGE}\n"
        f"Version: {VERSION}\n"
        f"Section: utils\n"
        f"Priority: optional\n"
        f"Architecture: {ARCH}\n"
        f"Installed-Size: {installed_kb}\n"
        "Maintainer: LineBoot Team <dev@lineboot.local>\n"
        "Depends: python3 (>= 3.8), python3-pyqt5 | python3-pyside6, parted, dosfstools, ntfs-3g, policykit-1\n"
        "Recommends: gdisk, exfatprogs | exfat-utils\n"
        "Description: Minimalist GPT Ventoy + multi-partition USB creator and batch cloner\n"
        " Cross-arch package supporting x86_64, ARM64 (Huawei Kirin/Kunpeng/Phytium),\n"
        " and LoongArch64 (Loongson 3A5000+) desktop distributions (Kylin/UOS/Debian/Ubuntu).\n"
    ).encode("utf-8")

    control_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=control_tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        _add_bytes_to_tar(tf, "./control", control_text, mode=0o644, mtime=mtime)
    control_tar_gz = _gzip_bytes(control_tar_buf.getvalue(), mtime)

    # Assemble Unix ar archive (.deb)
    deb_bytes = (
        b"!<arch>\n"
        + _ar_member("debian-binary", b"2.0\n", mtime)
        + _ar_member("control.tar.gz", control_tar_gz, mtime)
        + _ar_member("data.tar.gz", data_tar_gz, mtime)
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{PACKAGE}_{VERSION}_{ARCH}.deb"
    out_path.write_bytes(deb_bytes)
    return out_path, ventoy_embedded


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    out_path, ventoy_embedded = build_deb_with_info(root, root / "dist")
    ventoy_msg = f"embedded Ventoy ({ventoy_embedded})" if ventoy_embedded else "no offline Ventoy embedded"
    print(f"Built {out_path} ({out_path.stat().st_size / 1024:.1f} KB, {ventoy_msg})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
