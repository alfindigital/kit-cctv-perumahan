"""Video rekap dengan FFmpeg sungguhan: klip uji dibuat testsrc2, hasilnya diperiksa ffprobe."""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta

import pytest

from cctvai.probe import probe
from cctvai.recap_plan import Highlight
from cctvai.recap_video import build_recap_video
from cctvai.store import Store
from cctvai.tools import find_ffmpeg
from helpers import atom_order

pytestmark = pytest.mark.integrasi

T0 = datetime(2026, 12, 18, 10, 0, 0)
NAMES = {"depan": "Kamera Depan", "garasi": "Garasi"}


def make_clip(path, size, codec):
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=15", "-t", "10",
        "-c:v", codec, "-pix_fmt", "yuv420p", str(path),
    ]
    subprocess.run(command, check=True, timeout=120)


def light(camera, start, event_id):
    return Highlight(event_id, camera, "orang", start, 4.0, False, 0.9)


def test_video_rekap_h264_720p_dengan_faststart(tools_ready, tmp_path):
    store = Store(tmp_path / "data" / "cctvai.db")
    paths = {
        "a": tmp_path / "klip" / "depan" / "a.mp4",
        "b": tmp_path / "klip" / "depan" / "b.mp4",
        "c": tmp_path / "klip" / "garasi" / "c.mp4",
    }
    make_clip(paths["a"], "640x360", "libx264")
    make_clip(paths["b"], "640x360", "libx264")
    make_clip(paths["c"], "640x480", "libx265")
    store.add_clip("depan", paths["a"], T0, 10.0, paths["a"].stat().st_size)
    store.add_clip("depan", paths["b"], T0 + timedelta(minutes=1), 10.0, paths["b"].stat().st_size)
    store.add_clip("garasi", paths["c"], T0 + timedelta(minutes=2), 10.0, paths["c"].stat().st_size)
    highlights = [
        light("depan", T0 + timedelta(seconds=2), 1),
        light("depan", T0 + timedelta(minutes=1, seconds=3), 2),
        light("garasi", T0 + timedelta(minutes=2, seconds=1), 3),
    ]
    out_dir = tmp_path / "data" / "rekap"
    now = datetime(2026, 12, 19, 22, 0, 0)
    result = build_recap_video(store, highlights, NAMES, out_dir, now)
    assert result is not None
    assert result.parts == 3
    assert result.path == out_dir / "rekap-20261219-220000.mp4"
    assert result.path.is_file()
    info = probe(str(result.path))
    assert info.video_codec == "h264"
    assert (info.width, info.height) == (1280, 720)
    assert info.audio_codec is None
    assert info.duration == pytest.approx(12.0, abs=1.0)
    assert result.seconds == pytest.approx(12.0)
    order = atom_order(result.path)
    assert order.index("moov") < order.index("mdat")
    assert [item.name for item in out_dir.iterdir()] == [result.path.name]
    store.close()
