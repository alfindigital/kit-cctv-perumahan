from __future__ import annotations

import io
import logging
import threading
import time

import numpy as np
import pytest

from cctvai import frames
from cctvai.probe import ProbeError, StreamInfo

URL = "rtsp://127.0.0.1:8554/depan-kecil"
INFO = StreamInfo("h264", 640, 360, 15.0, False, None, None, "avc1")
WIDTH, HEIGHT = 640, 360


def picture(value: int) -> bytes:
    return bytes([value]) * (WIDTH * HEIGHT * 3)


class FakeProcess:
    """Pengganti proses FFmpeg: keluarannya sudah disiapkan, lalu habis."""

    def __init__(self, data: bytes) -> None:
        self.stdout = io.BytesIO(data)
        self.stderr = io.BytesIO(b"")
        self.killed = False

    def poll(self):
        return 0

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class LiveProcess:
    """Pengganti proses FFmpeg yang mengirim gambar yang disiapkan, lalu diam sampai dimatikan."""

    def __init__(self, pictures=()) -> None:
        self._pictures = list(pictures)
        self._dead = threading.Event()
        self.stdout = self
        self.stderr = io.BytesIO(b"")
        self.killed = False

    def read(self, size: int) -> bytes:
        if self._pictures:
            return self._pictures.pop(0)
        self._dead.wait()
        return b""

    def poll(self):
        return 0 if self.killed else None

    def kill(self):
        self.killed = True
        self._dead.set()

    def wait(self, timeout=None):
        return 0


class SilentProcess:
    """Pengganti FFmpeg yang langsung berhenti tanpa gambar dan meninggalkan pesan galat."""

    def __init__(self, error: bytes) -> None:
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(error)
        self.killed = False

    def poll(self):
        return 1

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 1


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ((640, 360), (640, 360)),
        ((1280, 720), (640, 360)),
        ((1920, 1080), (640, 360)),
        ((704, 576), (640, 524)),
        ((360, 640), (360, 640)),
        ((1080, 1920), (360, 640)),
        ((320, 240), (320, 240)),
        ((353, 241), (352, 240)),
    ],
)
def test_ukuran_gambar_deteksi_dijaga_bentuknya_dan_genap(source, expected):
    assert frames.frame_size(*source) == expected


def test_perintah_ffmpeg_mengirim_gambar_mentah_tanpa_suara():
    command = frames.build_frame_command("ffmpeg", URL, 640, 360, 2.0)
    assert command[command.index("-rtsp_transport") + 1] == "tcp"
    assert command[command.index("-i") + 1] == URL
    assert command[command.index("-vf") + 1] == "fps=2,scale=640:360"
    assert command[command.index("-pix_fmt") + 1] == "rgb24"
    assert "-an" in command and command[-3:] == ["-f", "rawvideo", "pipe:1"]


def test_gambar_terbaru_diambil_sekali_saja():
    started = []

    def spawn(command):
        started.append(command)
        # Gambar ketiga terpotong: tidak boleh dipakai.
        return FakeProcess(picture(10) + picture(20) + picture(30)[:100])

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=lambda url, timeout: INFO, backoff=(30.0,))
    reader.start()
    try:
        assert wait_until(lambda: reader.frames_read == 2)
        frame = reader.take()
        assert frame.image.shape == (HEIGHT, WIDTH, 3) and frame.image.dtype == np.uint8
        assert int(frame.image[0, 0, 0]) == 20
        assert frame.at == pytest.approx(time.time(), abs=5.0)
        assert reader.take() is None
        assert started[0][started[0].index("-vf") + 1] == "fps=2,scale=640:360"
    finally:
        reader.stop()


def test_ffmpeg_yang_berhenti_dinyalakan_lagi():
    count = {"spawn": 0}

    def spawn(command):
        count["spawn"] += 1
        return FakeProcess(picture(count["spawn"]))

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=lambda url, timeout: INFO, backoff=(0.01,))
    reader.start()
    try:
        assert wait_until(lambda: count["spawn"] >= 3)
        assert reader.frames_read >= 2
    finally:
        reader.stop()


def test_siaran_yang_belum_ada_ditunggu_tanpa_menyalakan_ffmpeg():
    answers = [ProbeError("not_found"), ProbeError("not_found"), INFO]
    started = []

    def probe(url, timeout):
        answer = answers.pop(0) if answers else INFO
        if isinstance(answer, Exception):
            raise answer
        return answer

    def spawn(command):
        started.append(command)
        return LiveProcess([picture(7)])

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=probe, backoff=(0.01,))
    assert reader.online is False
    reader.start()
    try:
        assert wait_until(lambda: reader.frames_read >= 1)
        assert reader.online is True
        assert len(started) == 1 and not answers
    finally:
        reader.stop()
    assert reader.online is False


def test_berhenti_mematikan_ffmpeg_yang_sedang_diam():
    processes = []

    def spawn(command):
        processes.append(LiveProcess())
        return processes[-1]

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=lambda url, timeout: INFO, backoff=(30.0,))
    reader.start()
    assert wait_until(lambda: len(processes) == 1)
    started = time.monotonic()
    reader.stop()
    assert time.monotonic() - started < 3.0
    assert processes[0].killed
    assert not any(thread.name == "gambar-depan" and thread.is_alive() for thread in threading.enumerate())
    assert reader.take() is None


def test_coba_lagi_pertama_memakai_jeda_pertama():
    asked = []

    def offline(url, timeout):
        asked.append(url)
        raise ProbeError("not_found")

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=None, probe_fn=offline, backoff=(0.0, 30.0))
    reader.start()
    try:
        # Jeda pertama 0 detik, jeda kedua 30 detik: pemeriksaan kedua harus terjadi segera.
        assert wait_until(lambda: len(asked) >= 2, 3.0)
    finally:
        reader.stop()


def test_galat_tak_terduga_dilaporkan_lalu_dicoba_lagi(caplog):
    attempts = []

    def spawn(command):
        attempts.append(command)
        if len(attempts) == 1:
            raise OSError("ffmpeg.exe diblokir antivirus")
        return LiveProcess([picture(9)])

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=lambda url, timeout: INFO, backoff=(0.01,))
    with caplog.at_level(logging.INFO, logger="cctvai"):
        reader.start()
        try:
            assert wait_until(lambda: reader.frames_read >= 1)
        finally:
            reader.stop()
    assert len(attempts) == 2
    assert "ffmpeg.exe diblokir antivirus" in caplog.text


def test_kamera_yang_belum_mengirim_gambar_ke_hub_tidak_disebut_alamat_salah(caplog):
    # Pembaca gambar memeriksa siaran di hub lokal, bukan di kamera. Hub menjawab "tidak ada" selama kamera mati,
    # alamat IP-nya berganti, atau kata sandinya salah; pesan "alamat siaran tidak ada di kamera" menyesatkan pembeli.
    def probe(url, timeout):
        raise ProbeError("not_found")

    def spawn(command):
        raise AssertionError("FFmpeg tidak boleh dinyalakan sebelum siarannya ada")

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=probe, backoff=(0.01,))
    with caplog.at_level(logging.INFO, logger="cctvai"):
        reader.start()
        try:
            assert wait_until(lambda: "Kamera depan:" in caplog.text)
        finally:
            reader.stop()
    assert "tidak ada di kamera" not in caplog.text
    assert "bagian setelah nomor port" not in caplog.text
    assert "menyala" in caplog.text and "python -m cctvai cek" in caplog.text


def test_ukuran_gambar_yang_belum_diketahui_ditunggu(caplog):
    answers = [
        StreamInfo("h264", None, None, None, False, None, None, "avc1"),
        StreamInfo("h264", 0, 0, 15.0, False, None, None, "avc1"),
        INFO,
    ]
    started = []

    def probe(url, timeout):
        return answers.pop(0) if answers else INFO

    def spawn(command):
        started.append(command)
        return LiveProcess([picture(5)])

    reader = frames.FrameReader("depan", URL, 2.0, ffmpeg="ffmpeg", spawn=spawn, probe_fn=probe, backoff=(0.01,))
    with caplog.at_level(logging.INFO, logger="cctvai"):
        reader.start()
        try:
            assert wait_until(lambda: reader.frames_read >= 1)
        finally:
            reader.stop()
    assert len(started) == 1
    assert "ukuran gambar belum diketahui" in caplog.text


def test_ffmpeg_yang_berhenti_tanpa_gambar_dilaporkan_sebabnya(caplog):
    error = b"Unrecognized option 'contoh'.\nError splitting the argument list: Option not found\n"
    reader = frames.FrameReader(
        "depan",
        URL,
        2.0,
        ffmpeg="ffmpeg",
        spawn=lambda command: SilentProcess(error),
        probe_fn=lambda url, timeout: INFO,
        backoff=(30.0,),
    )
    with caplog.at_level(logging.INFO, logger="cctvai"):
        reader.start()
        try:
            assert wait_until(lambda: "FFmpeg berhenti tanpa memberi gambar" in caplog.text)
        finally:
            reader.stop()
    assert "Option not found" in caplog.text
