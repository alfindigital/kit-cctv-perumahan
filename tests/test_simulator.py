from __future__ import annotations

import pytest

from cctvai import simulator
from cctvai.errors import KitError
from cctvai.hub import local_url, wait_stream
from cctvai.probe import ProbeError, probe
from helpers import CameraRig, free_port

PASSWORD = "p@ss#w&1"


def test_perintah_siaran_h264_dua_ukuran():
    command = simulator.build_publisher_command("ffmpeg", 19554)
    assert command.count("libx264") == 2
    assert "rtsp://127.0.0.1:19554/utama" in command and "rtsp://127.0.0.1:19554/kecil" in command
    assert "pcm_alaw" not in command
    assert command[command.index("-bf") + 1] == "0"


def test_perintah_siaran_h265_dengan_suara():
    command = simulator.build_publisher_command("ffmpeg", 19554, codec="h265", audio=True)
    assert command.count("libx265") == 2
    assert command.count("pcm_alaw") == 2


def test_perintah_siaran_dari_berkas_video_diputar_berulang(tmp_path):
    video = tmp_path / "toko.mp4"
    command = simulator.build_publisher_command("ffmpeg", 19554, video=video)
    start = command.index("-re")
    assert command[start : start + 5] == ["-re", "-stream_loop", "-1", "-i", str(video)]
    assert not any("testsrc2" in part for part in command)
    graph = command[command.index("-filter_complex") + 1]
    assert "fps=15" in graph and "scale=1280:720" in graph and "scale=640:360" in graph
    assert command.count("libx264") == 2
    assert command[command.index("-bf") + 1] == "0"


def test_berkas_video_yang_tidak_ada_ditolak(tmp_path):
    with pytest.raises(KitError) as caught:
        simulator.start_simulator(tmp_path, port=19554, video=tmp_path / "tidak-ada.mp4")
    assert "tidak-ada.mp4" in str(caught.value)


def test_kamera_tiruan_yang_dihentikan_saat_menunggu_portnya_ikut_dimatikan(tmp_path, monkeypatch):
    # Ctrl+C dalam detik pertama, saat server sudah menyala tetapi portnya belum siap: tanpa ini MediaMTX
    # kamera tiruan tertinggal memegang port 9554.
    processes = []

    class RecordingProcess:
        def __init__(self, name, command, env=None, quit_input=None):
            self.stopped = False
            processes.append(self)

        def start(self):
            pass

        def stop(self, timeout=10.0):
            self.stopped = True

    def interrupted(port, timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(simulator, "ManagedProcess", RecordingProcess)
    monkeypatch.setattr(simulator, "wait_port", interrupted)
    with pytest.raises(KeyboardInterrupt):
        simulator.start_simulator(tmp_path, port=free_port(), mediamtx="mediamtx-tiruan", ffmpeg="ffmpeg-tiruan")
    assert [process.stopped for process in processes] == [True]


def test_video_contoh_ada_di_folder_contoh():
    assert simulator.SAMPLE_VIDEO.name == "video-contoh.mp4"
    assert simulator.SAMPLE_VIDEO.parent.name == "contoh"
    assert simulator.SAMPLE_VIDEO.is_file()


def test_codec_tidak_dikenal_ditolak():
    with pytest.raises(KitError):
        simulator.build_publisher_command("ffmpeg", 19554, codec="mjpeg")


def test_pengaturan_tanpa_sandi_terbuka_untuk_latihan(tmp_path):
    text = simulator.write_config(tmp_path, 19554).read_text(encoding="utf-8")
    assert "rtspAddress: 127.0.0.1:19554" in text
    assert "authInternalUsers" not in text
    assert "utama:" in text and "kecil:" in text


def test_pengaturan_dengan_sandi(tmp_path):
    text = simulator.write_config(tmp_path, 19554, "admin", PASSWORD).read_text(encoding="utf-8")
    assert "user: admin" in text
    assert 'pass: "p@ss#w&1"' in text


@pytest.mark.parametrize(
    ("user", "password"),
    [("admin", "p:ss/1"), ("admin", 'p"ss'), ("ad min", "pass1234"), ("admin", None), (None, "pass1234")],
)
def test_sandi_tiruan_yang_tidak_didukung_ditolak(tmp_path, user, password):
    with pytest.raises(KitError):
        simulator.write_config(tmp_path, 19554, user, password)


def test_alamat_siaran_memakai_kode_persen():
    assert simulator.stream_urls(19554) == ("rtsp://127.0.0.1:19554/utama", "rtsp://127.0.0.1:19554/kecil")
    assert simulator.stream_urls(19554, "admin", PASSWORD) == (
        "rtsp://admin:p%40ss%23w%261@127.0.0.1:19554/utama",
        "rtsp://admin:p%40ss%23w%261@127.0.0.1:19554/kecil",
    )


@pytest.mark.integrasi
def test_tiruan_lewat_hub_dengan_sandi_khusus(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data uji \u00e9", password=PASSWORD) as rig:
        big = wait_stream(local_url("depan", port=rig.hub_port), 40.0)
        small = wait_stream(local_url("depan", small=True, port=rig.hub_port), 40.0)
        assert (big.video_codec, big.width, big.height, big.has_b_frames) == ("h264", 1280, 720, False)
        assert (small.width, small.height) == (640, 360)
        with pytest.raises(ProbeError) as caught:
            probe(simulator.stream_urls(rig.sim_port, "admin", "salah")[0], 5.0)
        assert caught.value.reason == "auth"
        text = (rig.data_dir / "hub" / "mediamtx.yml").read_text(encoding="utf-8")
        assert "rtsp://" not in text and "admin" not in text


@pytest.mark.integrasi
def test_hub_menyambung_sendiri_setelah_kamera_hidup(tools_ready, tmp_path):
    rig = CameraRig(tmp_path / "data")
    try:
        rig.start_hub()
        with pytest.raises(ProbeError) as caught:
            probe(local_url("depan", port=rig.hub_port), 5.0)
        assert caught.value.reason == "not_found"
        rig.start_camera()
        assert wait_stream(local_url("depan", port=rig.hub_port), 40.0).video_codec == "h264"
    finally:
        rig.close()


@pytest.mark.integrasi
def test_tiruan_h265_dengan_suara(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", codec="h265", audio=True) as rig:
        info = wait_stream(local_url("depan", port=rig.hub_port), 60.0)
        assert info.video_codec == "hevc"
        assert info.audio_codec == "pcm_alaw"
