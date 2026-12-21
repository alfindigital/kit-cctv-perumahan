from __future__ import annotations

import sys

import numpy as np
import pytest

from cctvai.config import DetectConfig
from cctvai.detector import Detector, load_detector
from cctvai.errors import KitError
from cctvai.models import builtin_groups, custom_groups, model_path
from cctvai.vision import YOLOV8, YOLOX


class FakeInput:
    name = "images"

    def __init__(self, shape):
        self.shape = shape


class FakeSession:
    """Pengganti sesi onnxruntime: selalu mengembalikan keluaran yang sama."""

    def __init__(self, input_shape, output, fail=None):
        self._input = FakeInput(input_shape)
        self.output = output
        self.fail = fail
        self.feeds = []

    def get_inputs(self):
        return [self._input]

    def run(self, names, feed):
        if self.fail is not None:
            raise self.fail
        self.feeds.append(feed)
        return [self.output]


def yolox_output(rows: int = 336, classes: int = 80) -> np.ndarray:
    """Keluaran model 128x128 dengan satu orang: kotak (52, 28) sampai (84, 44) di kanvas, skor 0,9 x 0,8."""
    output = np.zeros((1, rows, 5 + classes), dtype=np.float32)
    # Baris 72 adalah kotak kisi kolom 8, baris 4 pada langkah 8 piksel.
    output[0, 72, :6] = [0.5, 0.5, np.log(4.0), np.log(2.0), 0.9, 0.8]
    return output


def yolov8_output(classes: int = 2) -> np.ndarray:
    """Keluaran model 64x64 dengan satu benda kelas nomor 1: tengah (32, 32), lebar 16, tinggi 8, skor 0,9."""
    output = np.zeros((1, 4 + classes, 84), dtype=np.float32)
    output[0, :4, 10] = [32.0, 32.0, 16.0, 8.0]
    output[0, 5, 10] = 0.9
    return output


def test_keluaran_yolox_menjadi_deteksi_di_ukuran_gambar_asal():
    session = FakeSession([1, 3, 128, 128], yolox_output())
    detector = Detector(session, builtin_groups(), 0.5)
    assert (detector.layout, detector.input_size, detector.class_total) == (YOLOX, (128, 128), 80)
    found = detector.detect(np.zeros((128, 256, 3), dtype=np.uint8))
    assert [item.label for item in found] == ["orang"]
    assert found[0].score == pytest.approx(0.72)
    # Gambar 256x128 dikecilkan setengahnya, jadi kotak di gambar asal dua kali lebih besar.
    assert found[0].box == pytest.approx((104.0, 56.0, 168.0, 88.0))
    feed = session.feeds[-1]["images"]
    assert feed.shape == (1, 3, 128, 128) and feed.dtype == np.float32


def test_keluaran_yolov8_dikenali_dan_gambar_diletakkan_di_tengah():
    session = FakeSession([1, 3, 64, 64], yolov8_output())
    detector = Detector(session, custom_groups(("helm", "rompi")), 0.5)
    assert (detector.layout, detector.class_total) == (YOLOV8, 2)
    found = detector.detect(np.zeros((64, 128, 3), dtype=np.uint8))
    assert [item.label for item in found] == ["rompi"]
    assert found[0].box == pytest.approx((48.0, 24.0, 80.0, 40.0))
    feed = session.feeds[-1]["images"]
    # YOLOv8 memakai nilai 0 sampai 1; bidang kosong di atas dan bawah gambar berwarna abu-abu 114.
    assert feed[0, 0, 0, 0] == pytest.approx(114 / 255)
    assert feed[0, 0, 32, 32] == pytest.approx(0.0)


def test_skor_di_bawah_ambang_tidak_dilaporkan():
    detector = Detector(FakeSession([1, 3, 128, 128], yolox_output()), builtin_groups(), 0.8)
    assert detector.detect(np.zeros((128, 256, 3), dtype=np.uint8)) == []


def test_ukuran_masukan_yang_tidak_ditetapkan_model_dianggap_640():
    output = np.zeros((1, 8400, 85), dtype=np.float32)
    detector = Detector(FakeSession(["batch", 3, "height", "width"], output), builtin_groups(), 0.5)
    assert detector.input_size == (640, 640)


@pytest.mark.parametrize(
    ("input_shape", "output", "expected"),
    [
        ([1, 3, 128, 128], np.zeros((1, 10), dtype=np.float32), "bentuk keluaran"),
        ([1, 3, 128, 128], np.zeros((1, 500, 85), dtype=np.float32), "tidak cocok dengan ukuran masukan"),
        ([1, 10], np.zeros((1, 336, 85), dtype=np.float32), "bukan gambar"),
    ],
)
def test_model_yang_tidak_bisa_dipakai_ditolak_saat_dimuat(input_shape, output, expected):
    with pytest.raises(KitError) as caught:
        Detector(FakeSession(input_shape, output), builtin_groups(), 0.5)
    assert expected in str(caught.value)


def test_galat_dari_pustaka_model_menjadi_pesan_singkat():
    session = FakeSession([1, 3, 128, 128], yolox_output(), fail=RuntimeError("tensor rusak\nbaris kedua"))
    with pytest.raises(KitError) as caught:
        Detector(session, builtin_groups(), 0.5)
    assert "gagal dijalankan" in str(caught.value) and "tensor rusak" in str(caught.value)
    assert "baris kedua" not in str(caught.value)


def test_model_bawaan_yang_belum_dipasang_memberi_petunjuk(tmp_path):
    with pytest.raises(KitError) as caught:
        load_detector(DetectConfig(), tmp_path)
    assert "python -m cctvai pasang" in str(caught.value)


def test_model_khusus_yang_tidak_ada_menyebut_pengaturannya(tmp_path):
    detect = DetectConfig(custom_model=tmp_path / "helm.onnx", custom_classes=("helm",), classes=("helm",))
    with pytest.raises(KitError) as caught:
        load_detector(detect, tmp_path)
    assert "model_khusus" in str(caught.value) and "helm.onnx" in str(caught.value)


def test_pustaka_model_yang_gagal_dimuat_menjadi_galat_berpetunjuk(tmp_path, monkeypatch):
    # Pemanggil cukup menangkap KitError: bila pustaka model gagal dimuat, hanya deteksi yang berhenti.
    path = model_path(tmp_path, "ringan")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"isi model")
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    with pytest.raises(KitError) as caught:
        load_detector(DetectConfig(), tmp_path)
    assert "onnxruntime" in str(caught.value)
    assert "python -m pip install -r requirements.txt" in str(caught.value)


def test_berkas_model_rusak_memberi_petunjuk_pasang_ulang(tmp_path):
    path = model_path(tmp_path, "ringan")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"ini bukan model")
    with pytest.raises(KitError) as caught:
        load_detector(DetectConfig(), tmp_path)
    assert "rusak" in str(caught.value) and "python -m cctvai pasang" in str(caught.value)


def test_jumlah_inti_dan_isi_berkas_diteruskan_ke_pustaka_model(tmp_path, monkeypatch):
    seen = {}

    def session(data, sess_options=None, providers=None):
        seen.update(data=data, options=sess_options, providers=providers)
        return FakeSession([1, 3, 128, 128], yolox_output())

    monkeypatch.setattr("onnxruntime.InferenceSession", session)
    path = model_path(tmp_path, "ringan")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"isi model")
    detector = load_detector(DetectConfig(threshold=0.6), tmp_path, threads=3)
    assert detector.class_total == 80
    assert seen["data"] == b"isi model"
    assert seen["providers"] == ["CPUExecutionProvider"]
    assert (seen["options"].intra_op_num_threads, seen["options"].inter_op_num_threads) == (3, 1)


def test_inti_cpu_tidur_saat_menunggu_gambar_berikutnya(tmp_path, monkeypatch):
    # Tanpa setelan ini onnxruntime memutar inti CPU di antara dua gambar: diukur 1,24 inti terpakai terus
    # pada 2 gambar per detik, dan 0,35 inti dengan setelan ini. Spesifikasi menjanjikan kit yang ringan.
    seen = {}

    def session(data, sess_options=None, providers=None):
        seen["options"] = sess_options
        return FakeSession([1, 3, 128, 128], yolox_output())

    monkeypatch.setattr("onnxruntime.InferenceSession", session)
    path = model_path(tmp_path, "ringan")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"isi model")
    load_detector(DetectConfig(), tmp_path)
    try:
        spinning = seen["options"].get_session_config_entry("session.intra_op.allow_spinning")
    except RuntimeError:  # Pustaka menolak membaca setelan yang belum pernah diisi.
        spinning = None
    assert spinning == "0"


def test_model_khusus_dengan_jumlah_kelas_berbeda_ditolak(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "onnxruntime.InferenceSession",
        lambda data, sess_options=None, providers=None: FakeSession([1, 3, 64, 64], yolov8_output(classes=3)),
    )
    path = tmp_path / "helm.onnx"
    path.write_bytes(b"isi model")
    detect = DetectConfig(custom_model=path, custom_classes=("helm", "rompi"), classes=("helm",))
    with pytest.raises(KitError) as caught:
        load_detector(detect, tmp_path)
    assert "3 kelas" in str(caught.value) and "kelas_khusus" in str(caught.value)


def decoded_yolox_output(side: int = 128, classes: int = 2) -> np.ndarray:
    """Keluaran model YOLOX side x side yang diekspor dengan --decode_in_inference: pusat dan ukuran sudah dalam piksel."""
    rows = []
    for stride in (8, 16, 32):
        cells = side // stride
        for line in range(cells):
            for column in range(cells):
                center_x, center_y = (column + 0.5) * stride, (line + 0.5) * stride
                rows.append([center_x, center_y, 2.0 * stride, 2.0 * stride, 0.01] + [0.01] * classes)
    return np.asarray([rows], dtype=np.float32)


def test_model_khusus_yang_diekspor_dengan_decode_ditolak_dengan_petunjuk_ekspor_ulang(tmp_path, monkeypatch):
    # Bentuk keluarannya sama dengan model tanpa decode, jadi tanpa pemeriksaan ini kisi diterapkan dua kali dan
    # kotaknya menutupi seluruh gambar tanpa satu pesan pun (Ruling 12 menjanjikan penolakan).
    monkeypatch.setattr(
        "onnxruntime.InferenceSession",
        lambda data, sess_options=None, providers=None: FakeSession([1, 3, 128, 128], decoded_yolox_output()),
    )
    path = tmp_path / "helm.onnx"
    path.write_bytes(b"isi model")
    detect = DetectConfig(custom_model=path, custom_classes=("helm", "rompi"), classes=("helm",))
    with pytest.raises(KitError) as caught:
        load_detector(detect, tmp_path)
    message = str(caught.value)
    assert "--decode_in_inference" in message and "Ekspor ulang" in message
    assert message.isascii()


def test_model_khusus_tanpa_decode_tetap_diterima(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "onnxruntime.InferenceSession",
        lambda data, sess_options=None, providers=None: FakeSession([1, 3, 128, 128], yolox_output(classes=2)),
    )
    path = tmp_path / "helm.onnx"
    path.write_bytes(b"isi model")
    detect = DetectConfig(custom_model=path, custom_classes=("helm", "rompi"), classes=("helm",))
    assert load_detector(detect, tmp_path).class_total == 2


def test_model_bawaan_dengan_jumlah_kelas_berbeda_dianggap_rusak(tmp_path, monkeypatch):
    # Berkas lain yang kebetulan bernama yolox_tiny.onnx: pembeli cukup memasang ulang.
    monkeypatch.setattr(
        "onnxruntime.InferenceSession",
        lambda data, sess_options=None, providers=None: FakeSession([1, 3, 64, 64], yolov8_output(classes=3)),
    )
    path = model_path(tmp_path, "ringan")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"isi model")
    with pytest.raises(KitError) as caught:
        load_detector(DetectConfig(), tmp_path)
    assert "rusak" in str(caught.value) and "python -m cctvai pasang" in str(caught.value)
