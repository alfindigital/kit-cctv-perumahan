"""Model deteksi sungguhan pada video contoh: yang harus dikenali memang dikenali, pola uji tidak memicu apa pun."""
from __future__ import annotations

import pytest

from cctvai import cli
from cctvai.bench import measure
from cctvai.config import DetectConfig
from cctvai.detector import load_detector
from cctvai.simulator import SAMPLE_VIDEO
from cctvai.vision import YOLOX
from helpers import video_frames

pytestmark = pytest.mark.integrasi


def labels_per_second(detector) -> dict[float, set[str]]:
    """Kelas yang dikenali di tiap setengah detik video contoh."""
    frames = video_frames(SAMPLE_VIDEO, 2.0)
    assert len(frames) == 90
    return {index / 2: {item.label for item in detector.detect(frame)} for index, frame in enumerate(frames)}


def check_sample(found: dict[float, set[str]]) -> None:
    # Detik 0 sampai 12 dan 23 sampai 35 berisi pola uji: tidak boleh ada yang dikenali.
    assert [second for second, labels in found.items() if (second < 12 or 23 <= second < 35) and labels] == []
    crossing = set().union(*(labels for second, labels in found.items() if 12 <= second < 23))
    assert {"orang", "mobil", "motor"} <= crossing
    road = [labels for second, labels in found.items() if second >= 35]
    assert all("mobil" in labels for labels in road)


def test_model_ringan_mengenali_orang_mobil_dan_motor(tools_ready, model_ready):
    detector = load_detector(DetectConfig(), model_ready)
    assert (detector.layout, detector.input_size, detector.class_total) == (YOLOX, (416, 416), 80)
    check_sample(labels_per_second(detector))


def test_model_akurat_mengenali_orang_mobil_dan_motor(tools_ready, accurate_ready):
    detector = load_detector(DetectConfig(model="akurat"), accurate_ready)
    assert detector.input_size == (640, 640)
    check_sample(labels_per_second(detector))


def test_kotak_deteksi_berada_di_dalam_gambar(tools_ready, model_ready):
    detector = load_detector(DetectConfig(), model_ready)
    frame = video_frames(SAMPLE_VIDEO, 2.0, start=20.0, seconds=0.5)[0]
    found = detector.detect(frame)
    assert len(found) >= 4
    for item in found:
        left, top, right, bottom = item.box
        assert 0 <= left < right <= 640 and 0 <= top < bottom <= 360
        assert 0.5 <= item.score <= 1.0


def test_pengukuran_kecepatan_sungguhan_masuk_akal(model_ready):
    detector = load_detector(DetectConfig(), model_ready, threads=2)
    result = measure(detector, runs=5, warmup=1)
    assert 0.5 < result.median_ms < 5000
    assert result.slow_ms >= result.median_ms


def test_perintah_ukur_dengan_model_sungguhan(model_ready, tmp_path, capsys):
    arguments = ["ukur", "--pengaturan", str(tmp_path / "belum-ada.ini"), "--folder-data", str(model_ready)]
    assert cli.main(arguments) == 0
    out = capsys.readouterr().out
    assert "Waktu per gambar" in out and "Hasil" in out
    assert out.isascii()
