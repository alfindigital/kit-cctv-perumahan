from __future__ import annotations

import signal
import types

import pytest

from cctvai import cli
from cctvai.commands import tiruan
from cctvai.errors import KitError
from cctvai.probe import StreamInfo
from cctvai.simulator import SAMPLE_VIDEO

INFO = StreamInfo("h264", 1280, 720, 15.0, False, None, None, "avc1")


def fake_processes(stopped):
    process = types.SimpleNamespace(stop=lambda: stopped.append(1))
    return lambda data_dir, **options: (process, process)


def test_tiruan_mencetak_potongan_pengaturan(monkeypatch, tmp_path, capsys):
    stopped = []
    monkeypatch.setattr(tiruan, "start_simulator", fake_processes(stopped))
    monkeypatch.setattr(tiruan, "wait_stream", lambda url, timeout: INFO)
    assert cli.main(["tiruan", "--folder-data", str(tmp_path), "--durasi", "0.1"]) == 0
    out = capsys.readouterr().out
    assert "Kamera tiruan menyala: H.264 1280x720 15 fps, tanpa suara" in out
    assert "[kamera.tiruan]" in out
    assert "rtsp_utama = rtsp://127.0.0.1:9554/utama" in out
    assert "rtsp_kecil = rtsp://127.0.0.1:9554/kecil" in out
    assert len(stopped) == 2
    assert out.isascii()


def test_tiruan_tetap_mematikan_proses_bila_siaran_gagal(monkeypatch, tmp_path, capsys):
    stopped = []

    def fail(url, timeout):
        raise KitError("Siaran belum tersedia setelah 30 detik.")

    monkeypatch.setattr(tiruan, "start_simulator", fake_processes(stopped))
    monkeypatch.setattr(tiruan, "wait_stream", fail)
    assert cli.main(["tiruan", "--folder-data", str(tmp_path), "--port", "19554"]) == 2
    assert len(stopped) == 2
    assert "Siaran belum tersedia" in capsys.readouterr().err


@pytest.mark.parametrize("trouble", ["ctrl_c_kedua", "galat"])
def test_penutupan_tiruan_tetap_mematikan_server(monkeypatch, tmp_path, trouble):
    # Ctrl+C yang ditekan lagi saat penyiar sedang dihentikan, atau penyiar yang gagal dihentikan, tidak boleh
    # melewatkan server kamera tiruan: MediaMTX-nya tertinggal memegang port 9554.
    closed = []

    def stop_publisher():
        closed.append("penyiar")
        if trouble == "galat":
            raise RuntimeError("FFmpeg macet")
        signal.raise_signal(signal.SIGINT)

    server = types.SimpleNamespace(stop=lambda: closed.append("server"))
    publisher = types.SimpleNamespace(stop=stop_publisher)
    monkeypatch.setattr(tiruan, "start_simulator", lambda data_dir, **options: (server, publisher))
    monkeypatch.setattr(tiruan, "wait_stream", lambda url, timeout: INFO)
    try:
        cli.main(["tiruan", "--folder-data", str(tmp_path), "--durasi", "0.1"])
    except (KeyboardInterrupt, RuntimeError):
        pass  # kode lama: penutupan terpotong di tengah jalan
    assert closed == ["penyiar", "server"]


def recording_processes(seen):
    process = types.SimpleNamespace(stop=lambda: None)

    def start(data_dir, **options):
        seen.update(options)
        return process, process

    return start


def test_tiruan_tanpa_video_memakai_pola_uji(monkeypatch, tmp_path, capsys):
    seen = {}
    monkeypatch.setattr(tiruan, "start_simulator", recording_processes(seen))
    monkeypatch.setattr(tiruan, "wait_stream", lambda url, timeout: INFO)
    assert cli.main(["tiruan", "--folder-data", str(tmp_path), "--durasi", "0.1"]) == 0
    assert seen["video"] is None
    assert "pola uji" in capsys.readouterr().out


def test_tiruan_video_tanpa_nama_berkas_memakai_video_contoh(monkeypatch, tmp_path, capsys):
    seen = {}
    monkeypatch.setattr(tiruan, "start_simulator", recording_processes(seen))
    monkeypatch.setattr(tiruan, "wait_stream", lambda url, timeout: INFO)
    assert cli.main(["tiruan", "--folder-data", str(tmp_path), "--video", "--durasi", "0.1"]) == 0
    assert seen["video"] == SAMPLE_VIDEO
    out = capsys.readouterr().out
    assert "video-contoh.mp4" in out
    assert out.isascii()


def test_tiruan_video_pilihan_sendiri(monkeypatch, tmp_path):
    seen = {}
    video = tmp_path / "toko.mp4"
    monkeypatch.setattr(tiruan, "start_simulator", recording_processes(seen))
    monkeypatch.setattr(tiruan, "wait_stream", lambda url, timeout: INFO)
    assert cli.main(["tiruan", "--folder-data", str(tmp_path), "--video", str(video), "--durasi", "0.1"]) == 0
    assert seen["video"] == video.resolve()
