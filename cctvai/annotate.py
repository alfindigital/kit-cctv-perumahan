"""Menggambar kotak deteksi dan batas zona di atas gambar, lalu menjadikannya JPEG untuk Tampilan AI."""
from __future__ import annotations

import io
import zlib
from typing import Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .vision import Detection

COLORS = {"orang": (230, 57, 70), "mobil": (42, 157, 143), "motor": (244, 162, 97), "hewan": (131, 56, 236)}
EXTRA_COLORS = ((17, 138, 178), (239, 71, 111), (6, 214, 160), (255, 183, 3), (155, 93, 229), (0, 150, 199))
ZONE_COLOR = (255, 255, 255)
TEXT_COLOR = (255, 255, 255)
FULL_ZONE = (0.0, 0.0, 100.0, 100.0)
JPEG_QUALITY = 80
FONT_SIZE = 14


def color_of(label: str) -> tuple[int, int, int]:
    """Warna tetap per kelas. Kelas model khusus mengambil dari daftar cadangan, selalu sama untuk nama yang sama."""
    if label in COLORS:
        return COLORS[label]
    return EXTRA_COLORS[zlib.crc32(label.encode("utf-8")) % len(EXTRA_COLORS)]


def caption(detection: Detection) -> str:
    return f"{detection.label} {detection.score * 100:.0f}%"


def render(
    frame: np.ndarray, detections: Sequence[Detection], zone: tuple[float, float, float, float] = FULL_ZONE
) -> bytes:
    """Gambar asal tidak diubah. Hasil: isi berkas JPEG dengan kotak, label, dan batas zona."""
    image = Image.fromarray(frame).copy()
    draw = ImageDraw.Draw(image)
    width, height = image.size
    if tuple(zone) != FULL_ZONE:
        left, top, right, bottom = zone
        corners = (left * width / 100, top * height / 100, right * width / 100 - 1, bottom * height / 100 - 1)
        draw.rectangle(corners, outline=ZONE_COLOR, width=1)
    font = ImageFont.load_default(size=FONT_SIZE)
    for item in detections:
        color = color_of(item.label)
        left, top, right, bottom = item.box
        draw.rectangle((left, top, max(left, right - 1), max(top, bottom - 1)), outline=color, width=3)
        text = caption(item)
        text_left, text_top, text_right, text_bottom = draw.textbbox((0, 0), text, font=font)
        band_width, band_height = text_right - text_left + 8, text_bottom - text_top + 6
        # Pita label diletakkan di atas kotak; bila kotak menempel tepi atas, pita masuk ke dalam kotak.
        band_top = top - band_height if top >= band_height else top
        draw.rectangle((left, band_top, left + band_width, band_top + band_height), fill=color)
        draw.text((left + 4 - text_left, band_top + 3 - text_top), text, fill=TEXT_COLOR, font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return buffer.getvalue()
