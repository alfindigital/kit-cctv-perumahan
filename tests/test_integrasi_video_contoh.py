"""Video contoh bawaan kit: isinya sesuai janji dan bisa disiarkan berulang oleh kamera tiruan."""
from __future__ import annotations

import subprocess
import time

import pytest

from cctvai.hub import wait_stream
from cctvai.probe import probe
from cctvai.simulator import SAMPLE_VIDEO, start_simulator, stream_urls
from cctvai.tools import find_ffmpeg
from helpers import free_port

pytestmark = pytest.mark.integrasi


def test_video_contoh_sesuai_janji(tools_ready):
    info = probe(str(SAMPLE_VIDEO), 20.0)
    assert (info.video_codec, info.width, info.height) == ("h264", 640, 360)
    assert info.has_b_frames is False and info.audio_codec is None
    assert info.fps == pytest.approx(15.0)
    assert info.duration == pytest.approx(45.0, abs=0.5)
    # Cukup kecil untuk ikut di dalam berkas zip kit.
    assert SAMPLE_VIDEO.stat().st_size < 3_000_000


def test_video_pendek_disiarkan_berulang_tanpa_putus(tools_ready, tmp_path):
    short = tmp_path / "pendek.mp4"
    cut = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-ss", "18", "-t", "3"]
    subprocess.run(cut + ["-i", str(SAMPLE_VIDEO), "-c", "copy", str(short)], check=True, timeout=60)
    port = free_port()
    server, publisher = start_simulator(tmp_path / "data", port=port, video=short)
    try:
        main_url, small_url = stream_urls(port)
        small = wait_stream(small_url, 40.0)
        assert (small.video_codec, small.width, small.height) == ("h264", 640, 360)
        # Video 3 detik: dalam 8 detik berikutnya siaran melewati sambungan putaran paling sedikit dua kali.
        time.sleep(8.0)
        big = probe(main_url, 10.0)
        assert (big.width, big.height, big.has_b_frames) == (1280, 720, False)
        assert publisher.uptime > 8.0
    finally:
        publisher.stop()
        server.stop()
