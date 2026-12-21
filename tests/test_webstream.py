from __future__ import annotations

import threading
import time

from cctvai import webstream
from cctvai.config import CameraConfig
from cctvai.probe import ProbeError, StreamInfo

H264 = StreamInfo("h264", 640, 360, 15.0, False, None, None, "avc1")
H264_B_FRAMES = StreamInfo("h264", 1920, 1080, 25.0, True, None, None, "avc1")
H265 = StreamInfo("hevc", 640, 360, 15.0, False, None, None, "hev1")
MJPEG = StreamInfo("mjpeg", 640, 480, 10.0, False, None, None, None)
HUB = "rtsp://127.0.0.1:18554"


def camera(key, small=True):
    return CameraConfig(
        key=key,
        name=key.capitalize(),
        rtsp_main="rtsp://192.168.1.50:554/utama",
        rtsp_small="rtsp://192.168.1.50:554/kecil" if small else None,
    )


class FakeProcess:
    def __init__(self, name, command):
        self.name = name
        self.command = command
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self, timeout=10.0):
        self.stopped = True


class Rig:
    """WebStreams dengan pemeriksa siaran dan pembuat proses palsu."""

    def __init__(self, cameras, answers, probe=None):
        self.answers = {url: list(items) for url, items in answers.items()}
        self.asked: list[str] = []
        self.made: list[FakeProcess] = []
        self.streams = webstream.WebStreams(
            cameras,
            hub_port=18554,
            ffmpeg="ffmpeg",
            probe_fn=probe or self.probe,
            process_factory=self.factory,
            retry_seconds=0.01,
        )

    def probe(self, url, timeout_s):
        self.asked.append(url)
        items = self.answers[url]
        answer = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def factory(self, name, command):
        process = FakeProcess(name, command)
        self.made.append(process)
        return process


def wait_for(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return False


def test_hanya_h264_tanpa_b_frame_yang_diputar_langsung():
    assert not webstream.needs_transcode(H264)
    assert webstream.needs_transcode(H264_B_FRAMES)
    assert webstream.needs_transcode(H265)
    assert webstream.needs_transcode(MJPEG)


def test_perintah_ubah_format_membaca_hub_dan_menulis_ke_jalur_web():
    command = webstream.build_web_command("ffmpeg", f"{HUB}/depan-kecil", f"{HUB}/depan-web")
    assert command[0] == "ffmpeg"
    assert command[command.index("-i") + 1] == f"{HUB}/depan-kecil"
    assert command[-1] == f"{HUB}/depan-web"
    pairs = list(zip(command, command[1:]))
    wanted = (("-c:v", "libx264"), ("-bf", "0"), ("-pix_fmt", "yuv420p"), ("-f", "rtsp"), ("-rtsp_transport", "tcp"))
    for pair in wanted:
        assert pair in pairs
    assert "-an" in command
    assert command.index("-rtsp_transport") < command.index("-i")


def test_kamera_h264_ditonton_dari_siaran_kecil_tanpa_ffmpeg():
    rig = Rig([camera("depan")], {f"{HUB}/depan-kecil": [H264]})
    rig.streams.check_once()
    assert rig.streams.path_for("depan") == "depan-kecil"
    assert rig.made == []


def test_kamera_tanpa_siaran_kecil_ditonton_dari_siaran_utama():
    rig = Rig([camera("depan", small=False)], {f"{HUB}/depan": [H264]})
    rig.streams.check_once()
    assert rig.streams.path_for("depan") == "depan"


def test_kamera_h265_dibuatkan_jalur_web_oleh_ffmpeg():
    rig = Rig([camera("depan")], {f"{HUB}/depan-kecil": [H265]})
    rig.streams.check_once()
    assert rig.streams.path_for("depan") == "depan-web"
    [process] = rig.made
    assert process.started
    assert process.name == "tayangan-depan"
    assert process.command[process.command.index("-i") + 1] == f"{HUB}/depan-kecil"
    assert process.command[-1] == f"{HUB}/depan-web"


def test_kamera_yang_belum_menyala_belum_punya_jalur():
    rig = Rig([camera("depan")], {f"{HUB}/depan-kecil": [ProbeError("not_found"), H264]})
    rig.streams.check_once()
    assert rig.streams.path_for("depan") is None
    rig.streams.check_once()
    assert rig.streams.path_for("depan") == "depan-kecil"
    assert rig.streams.path_for("gudang") is None


def test_kamera_yang_sudah_jelas_tidak_diperiksa_lagi():
    answers = {f"{HUB}/depan-kecil": [H264], f"{HUB}/kasir-kecil": [ProbeError("not_found")]}
    rig = Rig([camera("depan"), camera("kasir")], answers)
    rig.streams.check_once()
    rig.streams.check_once()
    assert rig.asked.count(f"{HUB}/depan-kecil") == 1
    assert rig.asked.count(f"{HUB}/kasir-kecil") == 2


def test_pemeriksaan_di_latar_diulang_sampai_kamera_siap_lalu_berhenti_rapi():
    rig = Rig([camera("depan")], {f"{HUB}/depan-kecil": [ProbeError("not_found"), ProbeError("timeout"), H265]})
    rig.streams.start()
    try:
        assert wait_for(lambda: rig.streams.path_for("depan") == "depan-web")
    finally:
        rig.streams.stop()
    assert len(rig.asked) == 3
    [process] = rig.made
    assert process.stopped


def test_berhenti_saat_kamera_sedang_diperiksa_tidak_menyalakan_ffmpeg():
    probing = threading.Event()
    release = threading.Event()

    def slow_probe(url, timeout_s):
        probing.set()
        release.wait(5.0)
        return H265

    rig = Rig([camera("depan")], {}, probe=slow_probe)
    rig.streams.start()
    assert probing.wait(5.0)
    stopper = threading.Thread(target=rig.streams.stop)
    stopper.start()
    time.sleep(0.1)
    release.set()
    stopper.join(10.0)
    assert not stopper.is_alive()
    assert rig.made == []
    assert rig.streams.path_for("depan") is None
