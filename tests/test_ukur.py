from __future__ import annotations

import pytest

from cctvai import bench, cli
from cctvai.commands import ukur
from helpers import fake_token

SETTINGS = """[telegram]
token = {token}

[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://127.0.0.1:9554/utama

[kamera.kasir]
nama = Kamera Kasir
rtsp_utama = rtsp://127.0.0.1:9554/kecil

[deteksi]
model = akurat
fps = 4
"""


@pytest.fixture
def fast(monkeypatch):
    """Ganti pemuat model dan pengukurnya supaya tes tidak menjalankan model sungguhan."""
    seen = {}

    def load(detect, data_dir, threads=None):
        seen.update(detect=detect, data_dir=data_dir, threads=threads)
        return object()

    def measure(detector, runs=30, warmup=3):
        return bench.Measurement(runs=runs, median_ms=seen.get("median_ms", 20.0), slow_ms=25.0)

    monkeypatch.setattr(ukur, "load_detector", load)
    monkeypatch.setattr(ukur, "measure", measure)
    return seen


def test_ukur_tanpa_berkas_pengaturan_memakai_nilai_bawaan(fast, tmp_path, capsys):
    arguments = ["ukur", "--pengaturan", str(tmp_path / "pengaturan.ini"), "--folder-data", str(tmp_path / "data")]
    assert cli.main(arguments) == 0
    out = capsys.readouterr().out
    assert "model ringan" in out
    assert "Waktu per gambar : 20.0 ms" in out
    assert "Kecepatan        : 50 gambar per detik" in out
    assert "1 kamera x 2 gambar per detik = 2 gambar per detik" in out
    assert "CUKUP" in out and "4%" in out
    assert out.isascii()
    assert (fast["data_dir"], fast["threads"]) == ((tmp_path / "data").resolve(), None)


def test_ukur_membaca_model_dan_jumlah_kamera_dari_pengaturan(fast, tmp_path, capsys):
    path = tmp_path / "pengaturan.ini"
    path.write_text(SETTINGS.format(token=fake_token()), encoding="utf-8")
    assert cli.main(["ukur", "--pengaturan", str(path)]) == 0
    out = capsys.readouterr().out
    assert "model akurat" in out
    assert "2 kamera x 4 gambar per detik = 8 gambar per detik" in out
    assert fast["detect"].model == "akurat"
    assert fast["data_dir"] == (tmp_path / "data").resolve()


def test_ukur_dengan_batas_inti_ditandai_sebagai_perkiraan(fast, tmp_path, capsys):
    assert cli.main(["ukur", "--pengaturan", str(tmp_path / "x.ini"), "--inti", "2"]) == 0
    out = capsys.readouterr().out
    assert fast["threads"] == 2
    assert "2 inti prosesor" in out and "perkiraan" in out


def test_ukur_melapor_kurang_dengan_saran(fast, tmp_path, capsys):
    fast["median_ms"] = 800.0
    assert cli.main(["ukur", "--pengaturan", str(tmp_path / "x.ini")]) == 0
    out = capsys.readouterr().out
    assert "KURANG" in out and "Saran" in out


def test_ukur_menolak_jumlah_inti_nol(fast, tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["ukur", "--pengaturan", str(tmp_path / "x.ini"), "--inti", "0"])
    assert stop.value.code == 2
    assert "--inti" in capsys.readouterr().err


def test_ukur_tanpa_model_terpasang_memberi_petunjuk(tmp_path, capsys):
    arguments = ["ukur", "--pengaturan", str(tmp_path / "x.ini"), "--folder-data", str(tmp_path / "data")]
    assert cli.main(arguments) == 2
    assert "python -m cctvai pasang" in capsys.readouterr().err
