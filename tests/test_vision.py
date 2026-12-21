from __future__ import annotations

import math

import numpy as np
import pytest

from cctvai import vision
from cctvai.models import builtin_groups, custom_groups
from cctvai.vision import Detection, Fit

FULL = (0.0, 0.0, 100.0, 100.0)


def flat_frame(height=360, width=640, color=(10, 20, 30)):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = color
    return frame


def test_gambar_ditempatkan_di_pojok_kiri_atas_untuk_yolox():
    canvas, fit = vision.fit_frame(flat_frame(color=(200, 200, 200)), (416, 416), centered=False)
    assert canvas.shape == (416, 416, 3) and canvas.dtype == np.uint8
    assert fit == Fit(scale=0.65, left=0, top=0)
    assert tuple(canvas[0, 0]) == (200, 200, 200)
    assert tuple(canvas[233, 415]) == (200, 200, 200)
    assert tuple(canvas[234, 0]) == (114, 114, 114)


def test_gambar_ditempatkan_di_tengah_untuk_yolov8():
    canvas, fit = vision.fit_frame(flat_frame(color=(200, 200, 200)), (416, 416), centered=True)
    assert fit == Fit(scale=0.65, left=0, top=91)
    assert tuple(canvas[90, 0]) == (114, 114, 114)
    assert tuple(canvas[91, 0]) == (200, 200, 200)
    assert tuple(canvas[325, 0]) == (114, 114, 114)


def test_masukan_yolox_berurutan_biru_hijau_merah_tanpa_diskalakan():
    canvas, _ = vision.fit_frame(flat_frame(), (416, 416), centered=False)
    blob = vision.to_input(canvas, vision.YOLOX)
    assert blob.shape == (1, 3, 416, 416) and blob.dtype == np.float32
    assert [float(blob[0, channel, 0, 0]) for channel in range(3)] == [30.0, 20.0, 10.0]


def test_masukan_yolov8_berurutan_merah_hijau_biru_antara_nol_dan_satu():
    canvas, _ = vision.fit_frame(flat_frame(), (416, 416), centered=True)
    blob = vision.to_input(canvas, vision.YOLOV8)
    assert blob.shape == (1, 3, 416, 416) and blob.dtype == np.float32
    assert [round(float(blob[0, channel, 200, 0]) * 255) for channel in range(3)] == [10, 20, 30]


@pytest.mark.parametrize(
    ("shape", "layout", "classes"),
    [
        ((1, 3549, 85), "yolox", 80),
        ((1, 8400, 85), "yolox", 80),
        ((1, 8400, 7), "yolox", 2),
        ((1, 84, 8400), "yolov8", 80),
        ((1, 6, 8400), "yolov8", 2),
    ],
)
def test_tata_letak_dikenali_dari_bentuk_keluaran(shape, layout, classes):
    assert vision.layout_of(shape) == layout
    assert vision.class_count(shape) == classes


@pytest.mark.parametrize("shape", [(1, 85), (2, 3549, 85), (1, 3549, 85, 1), (1, 8400, 5), (1, 4, 8400)])
def test_bentuk_keluaran_yang_tidak_dikenal_ditolak(shape):
    with pytest.raises(ValueError):
        vision.class_count(shape)


def test_keluaran_yolox_diurai_dengan_kisi_tiga_ukuran():
    output = np.zeros((1, 3549, 85), dtype=np.float32)
    # Kisi langkah 8 berukuran 52x52: sel kolom 10 baris 5 ada di urutan 5 * 52 + 10.
    output[0, 5 * 52 + 10, :6] = [0.5, 0.25, math.log(4), math.log(2), 0.9, 0.8]
    # Kisi langkah 16 (26x26) mulai sesudah 52 * 52 baris: sel kolom 3 baris 2.
    output[0, 52 * 52 + 2 * 26 + 3, :7] = [0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.6]
    boxes, scores = vision.decode(output, (416, 416))
    assert boxes.shape == (3549, 4) and scores.shape == (3549, 80)
    assert boxes[5 * 52 + 10] == pytest.approx([68.0, 34.0, 100.0, 50.0])
    assert scores[5 * 52 + 10, 0] == pytest.approx(0.72)
    assert boxes[52 * 52 + 2 * 26 + 3] == pytest.approx([40.0, 24.0, 56.0, 40.0])
    assert scores[52 * 52 + 2 * 26 + 3, 1] == pytest.approx(0.6)


def test_keluaran_yolov8_diurai_tanpa_kisi():
    output = np.zeros((1, 6, 100), dtype=np.float32)
    output[0, :, 7] = [100.0, 50.0, 40.0, 20.0, 0.1, 0.85]
    boxes, scores = vision.decode(output, (640, 640))
    assert boxes.shape == (100, 4) and scores.shape == (100, 2)
    assert boxes[7] == pytest.approx([80.0, 40.0, 120.0, 60.0])
    assert scores[7] == pytest.approx([0.1, 0.85])


def test_jumlah_kotak_yolox_harus_cocok_dengan_ukuran_masukan():
    with pytest.raises(ValueError) as caught:
        vision.decode(np.zeros((1, 3549, 85), dtype=np.float32), (640, 640))
    assert "3549" in str(caught.value)


def test_kotak_yang_bertumpuk_dijadikan_satu():
    boxes = np.array([[0, 0, 100, 100], [5, 5, 105, 105], [200, 200, 300, 300]], dtype=np.float32)
    assert vision.nms(boxes, np.array([0.8, 0.9, 0.7], dtype=np.float32)) == [1, 2]


def rows_for(entries):
    """Susun kotak dan skor 80 kelas dari daftar (kotak, {nomor kelas: skor})."""
    boxes = np.array([box for box, _ in entries], dtype=np.float32)
    scores = np.zeros((len(entries), 80), dtype=np.float32)
    for row, (_, values) in enumerate(entries):
        for index, value in values.items():
            scores[row, index] = value
    return boxes, scores


def test_kelas_model_digabung_ke_nama_kit_dan_diurutkan_dari_skor_tertinggi():
    boxes, scores = rows_for(
        [
            ((10, 10, 110, 110), {7: 0.8, 2: 0.3}),  # truk 0.8 dan mobil 0.3: satu "mobil"
            ((12, 12, 112, 112), {2: 0.6}),  # mobil yang sama, kotak hampir sama
            ((300, 50, 360, 200), {16: 0.7}),  # anjing: hewan
            ((400, 50, 460, 200), {27: 0.95}),  # dasi: bukan kelas kit
            ((500, 50, 560, 200), {0: 0.4}),  # orang di bawah ambang
        ]
    )
    found = vision.pick(boxes, scores, builtin_groups(), 0.5, Fit(1.0, 0, 0), (640, 360))
    assert [(item.label, round(item.score, 2)) for item in found] == [("mobil", 0.8), ("hewan", 0.7)]


def test_kelas_berbeda_di_tempat_yang_sama_tetap_dua_deteksi():
    boxes, scores = rows_for([((100, 100, 200, 300), {0: 0.9}), ((100, 150, 220, 300), {3: 0.8})])
    found = vision.pick(boxes, scores, builtin_groups(), 0.5, Fit(1.0, 0, 0), (640, 360))
    assert [item.label for item in found] == ["orang", "motor"]


def test_kotak_dikembalikan_ke_ukuran_gambar_asal_lalu_dijepit():
    boxes = np.array([[65, 156, 130, 221], [390, 91, 500, 300]], dtype=np.float32)
    scores = np.array([[0.9], [0.8]], dtype=np.float32)
    found = vision.pick(boxes, scores, custom_groups(("helm",)), 0.5, Fit(0.65, 0, 91), (640, 360))
    assert found[0].box == pytest.approx((100.0, 100.0, 200.0, 200.0))
    assert found[1].box == pytest.approx((600.0, 0.0, 640.0, 321.5), abs=0.1)


def test_kotak_yang_habis_setelah_dijepit_dibuang():
    boxes = np.array([[700, 10, 760, 60]], dtype=np.float32)
    assert vision.pick(boxes, np.array([[0.9]], dtype=np.float32), custom_groups(("helm",)), 0.5, Fit(1.0, 0, 0), (640, 360)) == []


def test_titik_tengah_kotak_menentukan_masuk_zona():
    left = Detection("orang", 0.9, (50.0, 100.0, 150.0, 300.0))
    right = Detection("orang", 0.9, (350.0, 100.0, 450.0, 300.0))
    assert left.center == (100.0, 200.0)
    assert vision.inside_zone(left, FULL, (640, 360)) and vision.inside_zone(right, FULL, (640, 360))
    right_half = (50.0, 0.0, 100.0, 100.0)
    assert not vision.inside_zone(left, right_half, (640, 360))
    assert vision.inside_zone(right, right_half, (640, 360))
    top_strip = (0.0, 0.0, 100.0, 25.0)
    assert not vision.inside_zone(right, top_strip, (640, 360))
