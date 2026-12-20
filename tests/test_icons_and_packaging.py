from __future__ import annotations

import importlib.util
import io
import os
import struct
import tarfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lineboot.ui.icons import make_app_icon
from lineboot.ui.qt_compat import QtWidgets

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_build_deb():
    spec = importlib.util.spec_from_file_location(
        "lineboot_build_deb", PROJECT_ROOT / "packaging" / "linux" / "build_deb.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.build_deb
ICONS_ROOT = PROJECT_ROOT / "packaging" / "icons"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
EXPECTED_PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)
EXPECTED_ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def test_make_app_icon_renders_all_sizes() -> None:
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    icon = make_app_icon()
    assert not icon.isNull()
    for sz in (16, 32, 48, 256):
        pm = icon.pixmap(sz, sz)
        assert not pm.isNull()
        assert pm.width() == sz
        assert pm.height() == sz


def test_generated_ico_svg_and_png_pack() -> None:
    svg_path = ICONS_ROOT / "lineboot.svg"
    assert svg_path.exists()
    svg_txt = svg_path.read_text(encoding="utf-8")
    assert "<svg" in svg_txt and "</svg>" in svg_txt

    for sz in EXPECTED_PNG_SIZES:
        p = ICONS_ROOT / "hicolor" / f"{sz}x{sz}" / "apps" / "lineboot.png"
        assert p.exists(), f"Missing {p}"
        assert p.read_bytes().startswith(PNG_SIG)

    ico_path = ICONS_ROOT / "lineboot.ico"
    assert ico_path.exists()
    raw = ico_path.read_bytes()
    reserved, ico_type, count = struct.unpack_from("<HHH", raw, 0)
    assert reserved == 0
    assert ico_type == 1
    assert count == len(EXPECTED_ICO_SIZES)

    found_sizes = []
    for i in range(count):
        w, h, _colors, _res, planes, bpp, img_sz, img_off = struct.unpack_from(
            "<BBBBHHII", raw, 6 + i * 16
        )
        dim = 256 if w == 0 else w
        assert (256 if h == 0 else h) == dim
        assert planes == 1 and bpp == 32
        payload = raw[img_off : img_off + img_sz]
        assert len(payload) == img_sz
        if dim <= 48:
            bi_sz, bi_w, bi_h, bi_planes, bi_bpp, bi_comp = struct.unpack_from(
                "<IIIHHI", payload, 0
            )
            assert bi_sz == 40
            assert bi_w == dim
            assert bi_h == dim * 2
            assert bi_planes == 1 and bi_bpp == 32 and bi_comp == 0
        else:
            assert payload.startswith(PNG_SIG)
        found_sizes.append(dim)

    assert tuple(found_sizes) == EXPECTED_ICO_SIZES


def test_deb_embeds_lineboot_icon_pack_and_desktop_entry(tmp_path: Path) -> None:
    build_deb = _load_build_deb()
    deb_path = build_deb(PROJECT_ROOT, tmp_path)
    raw = deb_path.read_bytes()
    assert raw[:8] == b"!<arch>\n"
    pos = 8
    members = {}
    while pos < len(raw):
        hdr = raw[pos : pos + 60].decode("ascii")
        name = hdr[:16].strip()
        size = int(hdr[48:58].strip())
        pos += 60
        members[name] = raw[pos : pos + size]
        pos += size + (size % 2)

    with tarfile.open(fileobj=io.BytesIO(members["data.tar.gz"]), mode="r:gz") as dtf:
        names = set(dtf.getnames())
        desktop = dtf.extractfile("./usr/share/applications/lineboot.desktop").read().decode("utf-8")
        assert "Icon=lineboot" in desktop
        assert "./usr/share/icons/hicolor/scalable/apps/lineboot.svg" in names
        assert "./usr/share/icons/hicolor/256x256/apps/lineboot.png" in names
        assert "./usr/share/pixmaps/lineboot.png" in names
        for sz in EXPECTED_PNG_SIZES:
            assert f"./usr/share/icons/hicolor/{sz}x{sz}/apps/lineboot.png" in names
