from __future__ import annotations

"""Generate LineBoot cross-platform icon pack (PNG hicolor, SVG, multi-res Windows ICO)."""

import os
import struct
import sys
from pathlib import Path
from typing import List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lineboot.ui.icons import render_app_icon_image
from lineboot.ui.qt_compat import BUFFER_WRITE_ONLY, IMAGE_FORMAT_ARGB32, QtCore, QtGui, QtWidgets

PNG_SIZES: List[int] = [16, 24, 32, 48, 64, 128, 256, 512]
ICO_SIZES: List[int] = [16, 20, 24, 32, 40, 48, 64, 128, 256]

SVG_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">
  <rect x="16" y="16" width="224" height="224" rx="51.2" ry="51.2"
        fill="#FFFFFF" stroke="#D4D4D8" stroke-width="8"/>
  <g fill="none" stroke="#111111" stroke-width="21" stroke-linecap="round" stroke-linejoin="round">
    <rect x="49.92" y="67.84" width="156.16" height="120.32" rx="25.6" ry="25.6"/>
    <line x1="128" y1="67.84" x2="128" y2="188.16"/>
    <line x1="167.68" y1="67.84" x2="167.68" y2="188.16"/>
    <line x1="80.64" y1="128" x2="98.56" y2="128"/>
  </g>
</svg>
"""


def _qimage_to_png_bytes(img: QtGui.QImage) -> bytes:
    ba = QtCore.QByteArray()
    buf = QtCore.QBuffer(ba)
    buf.open(BUFFER_WRITE_ONLY)
    try:
        ok = img.save(buf, "PNG")
        if not ok:
            raise RuntimeError("Failed to encode QImage to PNG")
    finally:
        buf.close()
    return bytes(ba.data())


def _qimage_to_bgra_dib_bytes(img: QtGui.QImage) -> bytes:
    argb = img.convertToFormat(IMAGE_FORMAT_ARGB32)
    w = argb.width()
    h = argb.height()
    bpl = argb.bytesPerLine()
    raw = bytes(argb.constBits())
    expected_min = bpl * h
    if len(raw) < expected_min:
        raw = raw[:expected_min]

    # Bottom-up 32-bit BGRA scanlines (Qt Format_ARGB32 is BGRA in memory on little-endian hosts)
    xor_rows = bytearray()
    and_rows = bytearray()
    and_row_bytes = ((w + 31) // 32) * 4

    for y in range(h - 1, -1, -1):
        row_start = y * bpl
        row_px = raw[row_start : row_start + w * 4]
        xor_rows.extend(row_px)

        mask_row = bytearray(and_row_bytes)
        for x in range(w):
            alpha = row_px[x * 4 + 3]
            if alpha == 0:
                byte_idx = x // 8
                bit_idx = 7 - (x % 8)
                mask_row[byte_idx] |= 1 << bit_idx
        and_rows.extend(mask_row)

    header = struct.pack(
        "<IIIHHIIIIII",
        40,  # biSize
        w,  # biWidth
        h * 2,  # biHeight (XOR + AND)
        1,  # biPlanes
        32,  # biBitCount
        0,  # biCompression (BI_RGB)
        len(xor_rows) + len(and_rows),  # biSizeImage
        0,  # biXPelsPerMeter
        0,  # biYPelsPerMeter
        0,  # biClrUsed
        0,  # biClrImportant
    )
    return header + bytes(xor_rows) + bytes(and_rows)


def _build_ico_bytes(sizes: List[int]) -> bytes:
    payloads: List[bytes] = []
    for sz in sizes:
        img = render_app_icon_image(sz)
        if sz <= 48:
            payloads.append(_qimage_to_bgra_dib_bytes(img))
        else:
            payloads.append(_qimage_to_png_bytes(img))

    count = len(sizes)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    for sz, blob in zip(sizes, payloads):
        w_byte = 0 if sz >= 256 else sz
        h_byte = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(blob), offset))
        offset += len(blob)

    return header + bytes(entries) + b"".join(payloads)


def generate_icons(out_root: Path) -> None:
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    out_root.mkdir(parents=True, exist_ok=True)
    for sz in PNG_SIZES:
        target = out_root / "hicolor" / f"{sz}x{sz}" / "apps" / "lineboot.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        img = render_app_icon_image(sz)
        target.write_bytes(_qimage_to_png_bytes(img))

    svg_path = out_root / "lineboot.svg"
    svg_path.write_text(SVG_CONTENT, encoding="utf-8", newline="\n")

    ico_path = out_root / "lineboot.ico"
    ico_path.write_bytes(_build_ico_bytes(ICO_SIZES))

    print(f"Generated icons in {out_root}: {len(PNG_SIZES)} PNGs, lineboot.svg, lineboot.ico ({ico_path.stat().st_size} bytes)")


def main() -> int:
    generate_icons(ROOT / "packaging" / "icons")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
