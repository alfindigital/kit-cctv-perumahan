from __future__ import annotations

from cctvai import cli
from cctvai.commands import deteksi
from helpers import fake_token

SETTINGS = """[telegram]
token = {token}

[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://127.0.0.1:9554/utama
"""


def test_deteksi_meneruskan_durasi_dan_melaporkan_jumlah_kejadian(monkeypatch, tmp_path, capsys):
    seen = {}

    def run_detection(config, stop, duration=None):
        seen.update(cameras=[camera.key for camera in config.cameras], duration=duration, stop=stop.is_set())
        return 3

    monkeypatch.setattr(deteksi, "run_detection", run_detection)
    path = tmp_path / "pengaturan.ini"
    path.write_text(SETTINGS.format(token=fake_token()), encoding="utf-8")
    assert cli.main(["deteksi", "--pengaturan", str(path), "--durasi", "45"]) == 0
    assert seen == {"cameras": ["depan"], "duration": 45.0, "stop": False}
    out = capsys.readouterr().out
    assert "Selesai. Kejadian yang mulai selama berjalan: 3." in out
    assert out.isascii()


def test_deteksi_tanpa_berkas_pengaturan_menjelaskan_galatnya(tmp_path, capsys):
    assert cli.main(["deteksi", "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 2
    assert capsys.readouterr().err.startswith("Galat: ")
