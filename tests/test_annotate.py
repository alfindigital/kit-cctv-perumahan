from __future__ import annotations

import io

import numpy as np
from PIL import Image

from cctvai import annotate
from cctvai.vision import Detection

FULL = (0.0, 0.0, 100.0, 100.0)


def gray_frame(width: int = 640, height: int = 360) -> np.ndarray:
    return np.full((height, width, 3), 40, dtype=np.uint8)


def decode(data: bytes) -> np.ndarray:
    return np.asarray(Image.open(io.BytesIO(data)).convert("RGB")).astype(int)


def test_hasilnya_jpeg_seukuran_gambar_asal():
    data = annotate.render(gray_frame(), [], FULL)
    assert data[:2] == b"\xff\xd8"
    assert decode(data).shape == (360, 640, 3)


def test_gambar_tanpa_deteksi_dan_zona_penuh_tidak_digambari():
    pixels = decode(annotate.render(gray_frame(), [], FULL))
    assert abs(pixels - 40).max() <= 3


def test_kotak_orang_digambar_dengan_warnanya():
    found = [Detection("orang", 0.87, (100.0, 100.0, 300.0, 300.0))]
    pixels = decode(annotate.render(gray_frame(), found, FULL))
    red, green, blue = annotate.color_of("orang")
    edge = pixels[200, 101]
    assert abs(edge[0] - red) < 60 and abs(edge[1] - green) < 60 and abs(edge[2] - blue) < 60
    # Bagian dalam kotak tidak diisi.
    assert abs(pixels[200, 200] - 40).max() <= 6
    # Di atas kotak ada pita label.
    assert abs(pixels[92, 110] - 40).max() > 30


def test_label_berisi_nama_kelas_dan_persen():
    assert annotate.caption(Detection("orang", 0.874, (0.0, 0.0, 10.0, 10.0))) == "orang 87%"


def test_label_di_tepi_atas_tetap_di_dalam_gambar():
    found = [Detection("mobil", 0.9, (10.0, 0.0, 200.0, 100.0))]
    pixels = decode(annotate.render(gray_frame(), found, FULL))
    assert abs(pixels[6, 20] - 40).max() > 30


def test_zona_sebagian_diberi_garis_batas():
    pixels = decode(annotate.render(gray_frame(), [], (25.0, 25.0, 75.0, 75.0)))
    # Sudut kiri atas zona ada di (160, 90).
    assert abs(pixels[90, 300] - 40).max() > 30
    assert abs(pixels[20, 20] - 40).max() <= 6


def test_kelas_berbeda_mendapat_warna_berbeda_dan_tetap():
    names = ("orang", "mobil", "motor", "hewan", "helm", "rompi")
    colors = [annotate.color_of(name) for name in names]
    assert len(set(colors[:4])) == 4
    assert colors == [annotate.color_of(name) for name in names]


def test_gambar_asal_tidak_diubah():
    frame = gray_frame()
    annotate.render(frame, [Detection("orang", 0.9, (10.0, 10.0, 100.0, 100.0))], FULL)
    assert int(frame.min()) == 40 and int(frame.max()) == 40
