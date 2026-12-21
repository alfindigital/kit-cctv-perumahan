"""Deteksi ujung ke ujung dengan model sungguhan: dari gambar video contoh sampai kejadian dan fotonya di catatan."""
from __future__ import annotations

import io
import shutil
import threading
from datetime import datetime, timedelta

import pytest
from PIL import Image

from cctvai.config import DetectConfig
from cctvai.detect_loop import DetectionService, run_detection
from cctvai.detector import load_detector
from cctvai.events import START
from cctvai.frames import Frame
from cctvai.models import model_path
from cctvai.simulator import SAMPLE_VIDEO
from cctvai.store import Store
from helpers import CameraRig, kit_config, video_frames

pytestmark = pytest.mark.integrasi

VIDEO_START = datetime(2026, 12, 17, 9, 0, 0)


class ListReader:
    online = True

    def __init__(self, frames) -> None:
        self.frames = list(frames)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def take(self):
        return self.frames.pop(0) if self.frames else None


def test_kejadian_dari_video_contoh_sesuai_isinya(tools_ready, model_ready, tmp_path):
    """Tiap gambar diberi waktu buatan (2 gambar per detik), jadi hasilnya tidak bergantung pada kecepatan komputer."""
    base = VIDEO_START.timestamp()
    images = video_frames(SAMPLE_VIDEO, 2.0)
    reader = ListReader(Frame(image, base + index / 2) for index, image in enumerate(images))
    now = [base]
    config = kit_config(tmp_path / "data")
    store = Store(config.data_dir / "cctvai.db")
    try:
        service = DetectionService(
            config,
            store,
            detector=load_detector(DetectConfig(), model_ready),
            reader_factory=lambda camera, url, fps: reader,
            clock=lambda: now[0],
        )
        service.start(threaded=False)
        for index in range(len(images)):
            now[0] = base + index / 2
            assert service.process_once() == 1
        # Sepuluh detik setelah video habis, kejadian terakhir ikut ditutup.
        now[0] = base + 60.0
        service.process_once()
        service.stop()
        found = store.events_between(VIDEO_START - timedelta(minutes=1), VIDEO_START + timedelta(minutes=5))
    finally:
        store.close()

    starts = {}
    for event in sorted(found, key=lambda item: item.started_at):
        starts.setdefault(event.label, []).append((event.started_at - VIDEO_START).total_seconds())
    # Tidak ada kejadian yang mulai saat pola uji tayang (detik 0 sampai 12 dan 23 sampai 35).
    assert all(12 <= second < 23 or second >= 35 for seconds in starts.values() for second in seconds)
    assert sorted(starts) == ["mobil", "motor", "orang"]
    # Perlintasan kereta: orang dan mobil sejak awal, motor menyusul. Jalan raya: mobil, lalu seorang pejalan kaki.
    assert len(starts["orang"]) == 2 and 12 <= starts["orang"][0] <= 13 and 40 <= starts["orang"][1] <= 42
    assert len(starts["mobil"]) == 2 and 12 <= starts["mobil"][0] <= 13 and 35 <= starts["mobil"][1] <= 36
    assert len(starts["motor"]) == 1 and 17 <= starts["motor"][0] <= 19
    for event in found:
        assert event.ended_at is not None and event.ended_at >= event.started_at
        assert event.score >= 0.5
        with Image.open(io.BytesIO(event.photo.read_bytes())) as photo:
            assert photo.format == "JPEG" and photo.size == (640, 360)
        assert event.photo.parent == config.data_dir / "kejadian" / "2026-12-17"


def test_perintah_deteksi_lewat_kamera_tiruan_dan_hub(tools_ready, model_ready, tmp_path):
    """Satu putaran penuh video contoh lewat RTSP: kamera tiruan, hub, pembaca gambar, model, sampai catatan."""
    rig = CameraRig(tmp_path / "data", video=SAMPLE_VIDEO)
    config = kit_config(rig.data_dir, cameras=(rig.camera,))
    target = model_path(config.data_dir, "ringan")
    target.parent.mkdir(parents=True)
    shutil.copyfile(model_path(model_ready, "ringan"), target)
    seen = []
    try:
        rig.start_camera()
        started = run_detection(
            config,
            threading.Event(),
            hub_port=rig.hub_port,
            duration=60.0,
            on_event=lambda camera, change, event: seen.append((camera.key, change.kind, event.label)),
        )
    finally:
        rig.close()
    labels = {label for key, kind, label in seen if kind == START}
    assert {key for key, kind, label in seen} == {"depan"}
    # Video 45 detik diputar berulang, jadi dalam 60 detik semua isinya lewat paling sedikit sekali.
    assert {"orang", "mobil", "motor"} <= labels
    assert started == len([item for item in seen if item[1] == START]) >= 3
    store = Store(config.data_dir / "cctvai.db")
    try:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        saved = store.events_between(today - timedelta(days=1), today + timedelta(days=2))
    finally:
        store.close()
    assert len(saved) == started
    # Saat perintah berhenti, tidak ada kejadian yang tertinggal terbuka.
    assert all(event.ended_at is not None for event in saved)
    assert all(event.photo is not None and event.photo.is_file() for event in saved)
