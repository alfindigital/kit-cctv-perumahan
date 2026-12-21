"""Pembaca gambar dengan FFmpeg dan MediaMTX sungguhan: siaran kecil, siaran utama H.265, dan sambung ulang."""
from __future__ import annotations

import time

import pytest

from cctvai.frames import FrameReader
from cctvai.hub import local_url
from cctvai.simulator import SAMPLE_VIDEO
from helpers import CameraRig

pytestmark = pytest.mark.integrasi


def next_frame(reader: FrameReader, timeout: float):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = reader.take()
        if frame is not None:
            return frame
        time.sleep(0.05)
    return None


def wait_until(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def test_dua_gambar_per_detik_dari_siaran_kecil(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", video=SAMPLE_VIDEO) as rig:
        reader = FrameReader("depan", local_url("depan", small=True, port=rig.hub_port), 2.0)
        reader.start()
        try:
            stamps = []
            for _ in range(5):
                frame = next_frame(reader, 40.0)
                assert frame is not None
                assert frame.image.shape == (360, 640, 3)
                stamps.append(frame.at)
            # Lima gambar pada 2 gambar per detik berjarak kira-kira 2 detik dari yang pertama sampai yang kelima.
            assert 1.0 < stamps[-1] - stamps[0] < 6.0
            assert reader.online is True
        finally:
            reader.stop()
        assert reader.online is False


def test_siaran_utama_h265_dikecilkan_untuk_deteksi(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", codec="h265") as rig:
        reader = FrameReader("depan", local_url("depan", port=rig.hub_port), 2.0)
        reader.start()
        try:
            frame = next_frame(reader, 60.0)
            assert frame is not None
            assert frame.image.shape == (360, 640, 3)
            # Pola uji berwarna-warni, jadi gambarnya tidak mungkin polos.
            assert int(frame.image.max()) - int(frame.image.min()) > 100
        finally:
            reader.stop()


def test_menyambung_lagi_setelah_kamera_mati_lalu_hidup(tools_ready, tmp_path):
    rig = CameraRig(tmp_path / "data")
    reader = FrameReader("depan", local_url("depan", small=True, port=rig.hub_port), 2.0, backoff=(0.5,))
    try:
        rig.start_hub()
        reader.start()
        # Kamera belum hidup: pembaca menunggu tanpa galat.
        time.sleep(2.0)
        assert reader.take() is None and reader.online is False
        rig.start_camera()
        assert next_frame(reader, 60.0) is not None
        rig.stop_camera()
        assert wait_until(lambda: reader.online is False, 40.0)
        # Gambar terakhir sebelum kamera mati dibuang dulu, supaya yang diperiksa benar-benar gambar baru.
        reader.take()
        restarted = time.time()
        rig.start_camera()
        frame = next_frame(reader, 60.0)
        assert frame is not None and frame.at > restarted
        assert reader.online is True
    finally:
        reader.stop()
        rig.close()
