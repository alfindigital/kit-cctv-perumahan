"""Perekam dan dashboard sebagai bagian yang bisa dipakai ulang oleh perintah jalan."""
from __future__ import annotations

import logging
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from cctvai import dashboard as dashboard_module
from cctvai import supervisor
from cctvai.config import CameraConfig, Config, DashboardConfig, RecordConfig, TelegramConfig
from cctvai.dashboard import DashboardParts, DashboardServer, check_dashboard_port, report_event
from cctvai.errors import KitError
from cctvai.events import Change
from cctvai.probe import StreamInfo
from cctvai.recorder import clips_dir
from cctvai.sender import ChatInfo
from cctvai.store import SENT, SKIPPED, Store
from cctvai.supervisor import UP_AFTER_SECONDS, RecordingService, run_recording
from helpers import fake_token, free_port

CLIP = StreamInfo("h264", 1280, 720, 15.0, False, None, 60.0, "avc1")
OWNER, ARCHIVE = 111, -100123
CAMERAS = (CameraConfig(key="depan", name="Kamera Depan", rtsp_main="rtsp://192.168.1.50:554/utama"),)


def wait_until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(condition())


def fake_probe(target, timeout_s=10.0):
    return CLIP


class FakeSender:
    def __init__(self):
        self.calls = []
        self.videos = []

    def check(self):
        self.calls.append("check")
        return "@uji_bot"

    def chat_info(self, chat_id):
        self.calls.append(f"chat_info {chat_id}")
        return ChatInfo(chat_id, "private", "Uji")

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.videos.append((chat_id, path.name))

    def send_message(self, chat_id, text):
        pass


class FakeProcess:
    def __init__(self, uptime=lambda: 100.0):
        self._uptime = uptime
        self.stopped = 0

    @property
    def uptime(self):
        return self._uptime()

    def stop(self, timeout=10.0):
        self.stopped += 1


class FakeStreams:
    def path_for(self, key):
        return "depan-kecil"


class FakeDetection:
    def latest_image(self, key):
        return None

    def status(self):
        return {}


class NoPtz:
    def get(self, key):
        return None


@pytest.fixture
def stage(monkeypatch):
    """Ganti hub dan perekam dengan tiruan supaya tes ini tidak butuh FFmpeg maupun MediaMTX."""
    made = {"hub": [], "recorders": {}, "started": [], "uptime": lambda: 100.0}

    def fake_hub(data_dir, cameras, port=8554, mediamtx=None):
        made["hub"].append(FakeProcess())
        return made["hub"][-1]

    def fake_recorder(camera, record, data_dir, hub_port=8554, ffmpeg=None, probe_fn=None, on_restart=None):
        made["recorders"][camera.key] = FakeProcess(lambda: made["uptime"]())
        made["started"].append(made["recorders"][camera.key])
        return made["recorders"][camera.key]

    monkeypatch.setattr(supervisor, "start_hub", fake_hub)
    monkeypatch.setattr(supervisor, "start_recorder", fake_recorder)
    monkeypatch.setattr(supervisor, "LOOP_SECONDS", 0.05)
    return made


def make_config(data_dir: Path, **record):
    telegram = TelegramConfig(fake_token(), OWNER, ARCHIVE, None, None)
    return Config(data_dir.parent / "pengaturan.ini", data_dir, telegram, CAMERAS, RecordConfig(**record), {})


def make_clips(data_dir: Path, *minutes: int) -> None:
    folder = clips_dir(data_dir, "depan")
    folder.mkdir(parents=True, exist_ok=True)
    for minute in minutes:
        (folder / f"20261217-08{minute:02d}00.mp4").write_bytes(b"x" * 500)


class RecordingUploader:
    """Pengunggah tiruan: mencatat kabar dan putaran, tanpa Telegram."""

    def __init__(self, fail=None, disk_low=False):
        self.notices = []
        self.rounds = 0
        self.fail = fail
        self.disk_low = disk_low

    def notify(self, text):
        self.notices.append(text)

    def run_once(self):
        self.rounds += 1
        if self.fail is not None:
            raise self.fail

        class Result:
            sent = 0
            skipped = 0

        return Result()


def make_service(tmp_path, uploader=None, camera_count=1):
    data = tmp_path / "data"
    config = make_config(data)
    store = Store(data / "cctvai.db")
    uploader = uploader or RecordingUploader()
    service = RecordingService(config, store, uploader, probe_fn=fake_probe)
    return config, store, uploader, service


def test_start_menyalakan_satu_perekam_per_kamera(tmp_path, stage):
    config, store, uploader, service = make_service(tmp_path)
    try:
        assert stage["recorders"] == {}
        service.start()
        assert list(stage["recorders"]) == ["depan"]
        assert len(stage["started"]) == 1
    finally:
        service.stop()
        store.close()


def test_putaran_mencatat_dan_mengirim_klip_yang_selesai(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    config = make_config(data)
    store = Store(data / "cctvai.db")
    sender = FakeSender()
    from cctvai.uploader import Uploader

    uploader = Uploader(
        store, sender, ARCHIVE, {"depan": "Kamera Depan"}, data, keep_hours=0, min_free_gb=0.0, probe_fn=fake_probe
    )
    service = RecordingService(config, store, uploader, probe_fn=fake_probe)
    try:
        service.start()
        service.run_round()
        assert sender.videos == [(ARCHIVE, "20261217-080000.mp4")]
        assert store.counts() == {SENT: 1}
    finally:
        service.stop()
        store.close()


def test_kamera_putus_dikabarkan_lewat_pengunggah(tmp_path, stage, monkeypatch):
    stage["uptime"] = lambda: 0.0
    monkeypatch.setattr(supervisor, "DOWN_AFTER_SECONDS", 0.0)
    config, store, uploader, service = make_service(tmp_path)
    try:
        service.start()
        service.run_round()
        assert len(uploader.notices) == 1 and "Kamera Depan tidak mengirim gambar" in uploader.notices[0]
        stage["uptime"] = lambda: 100.0
        service.run_round()
        assert len(uploader.notices) == 2 and "sudah kembali mengirim gambar" in uploader.notices[1]
    finally:
        service.stop()
        store.close()


def test_galat_satu_putaran_tidak_lolos_dan_dicatat_sekali(tmp_path, stage, caplog):
    uploader = RecordingUploader(fail=RuntimeError("macet"))
    config, store, uploader, service = make_service(tmp_path, uploader)
    try:
        service.start()
        with caplog.at_level(logging.ERROR, logger="cctvai"):
            service.run_round()
            service.run_round()
        assert uploader.rounds == 2
        assert caplog.text.count("Satu putaran kerja gagal") == 1
    finally:
        service.stop()
        store.close()


def test_stop_dua_kali_dan_sebelum_start_aman(tmp_path, stage):
    config, store, uploader, service = make_service(tmp_path)
    try:
        service.stop()
        service.start()
        service.stop()
        service.stop()
        assert stage["recorders"]["depan"].stopped >= 1
    finally:
        store.close()


def test_finish_mencatat_klip_terakhir(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    config, store, uploader, service = make_service(tmp_path)
    try:
        service.start()
        service.stop()
        service.finish()
        assert [clip.path.name for clip in store.pending_clips()] == ["20261217-080000.mp4", "20261217-080100.mp4"]
        assert uploader.rounds == 1
    finally:
        store.close()


def test_finish_terus_memutuskan_klip_walau_satu_putaran_hanya_melewati(tmp_path, stage):
    # Satu putaran memeriksa paling banyak 5 klip; klip sesudahnya tetap diputuskan sebelum program berhenti.
    from cctvai.uploader import SEND, SKIP, Uploader

    data = tmp_path / "data"
    make_clips(data, *range(7))
    config = make_config(data)
    store = Store(data / "cctvai.db")
    sender = FakeSender()
    uploader = Uploader(
        store, sender, ARCHIVE, {"depan": "Kamera Depan"}, data, min_free_gb=0.0, probe_fn=fake_probe,
        clock=lambda: datetime(2026, 12, 17, 8, 10),
        choose=lambda clip: SEND if clip.path.name == "20261217-080600.mp4" else SKIP,
    )
    service = RecordingService(config, store, uploader, probe_fn=fake_probe)
    try:
        service.start()
        service.stop()
        service.finish()
        assert store.counts() == {SKIPPED: 6, SENT: 1}
        assert sender.videos == [(ARCHIVE, "20261217-080600.mp4")]
    finally:
        store.close()


def test_recording_menunggu_waktu_naik_dan_dijeda_disk(tmp_path, stage):
    uploader = RecordingUploader()
    config, store, uploader, service = make_service(tmp_path, uploader)
    try:
        assert service.recording("depan") is False
        service.start()
        stage["uptime"] = lambda: UP_AFTER_SECONDS - 1
        assert service.recording("depan") is False
        stage["uptime"] = lambda: UP_AFTER_SECONDS
        assert service.recording("depan") is True
        assert service.recording("tidak-ada") is False
        uploader.disk_low = True
        service.run_round()
        assert service.paused is True
        assert service.recording("depan") is False
        uploader.disk_low = False
        service.run_round()
        assert service.paused is False
        assert service.recording("depan") is True
    finally:
        service.stop()
        store.close()


def test_pesan_mode_kejadian_menyebut_jalan(tmp_path, stage):
    sender = FakeSender()
    config = make_config(tmp_path / "data", upload_mode="kejadian")
    with pytest.raises(KitError) as caught:
        run_recording(config, threading.Event(), sender=sender, probe_fn=fake_probe)
    assert str(caught.value) == (
        "[rekam] mode_unggah = kejadian butuh deteksi, jadi hanya bisa dipakai lewat: python -m cctvai jalan. "
        "Untuk perintah rekam isi: mode_unggah = semua"
    )
    assert sender.calls == [] and stage["hub"] == []


def web_parts(tmp_path, port):
    store = Store(tmp_path / "data" / "cctvai.db")
    parts = DashboardParts(
        cameras=CAMERAS,
        store=store,
        streams=FakeStreams(),
        ptz=NoPtz(),
        detection=FakeDetection(),
        detection_problem=None,
        whep_port=18889,
        password="",
        data_dir=tmp_path / "data",
        clock=datetime.now,
    )
    return store, parts, DashboardConfig(port=port)


def get_status(port):
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        return client.get(f"http://127.0.0.1:{port}/api/status")


def test_server_dashboard_melayani_lalu_menutup_port(tmp_path):
    port = free_port()
    store, parts, settings = web_parts(tmp_path, port)
    server = DashboardServer(parts, settings)
    try:
        server.start()
        assert get_status(port).status_code == 200
        server.stop()
        assert wait_until(lambda: not dashboard_module.port_open(port), 5.0)
        server.stop()
    finally:
        server.stop()
        store.close()


def test_server_dashboard_stop_sebelum_start_aman(tmp_path):
    store, parts, settings = web_parts(tmp_path, free_port())
    try:
        DashboardServer(parts, settings).stop()
    finally:
        store.close()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_server_dashboard_gagal_start_memberi_pesan_port(tmp_path):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        store, parts, settings = web_parts(tmp_path, port)
        server = DashboardServer(parts, settings)
        try:
            with pytest.raises(KitError) as caught:
                server.start()
        finally:
            server.stop()
            store.close()
    assert f"port {port}" in str(caught.value) and "[dashboard] port" in str(caught.value)


def test_periksa_port_menolak_port_yang_sedang_didengar():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(KitError) as caught:
            check_dashboard_port(DashboardConfig(port=port))
    assert f"Port {port} " in str(caught.value) and "[dashboard] port" in str(caught.value)
    check_dashboard_port(DashboardConfig(port=free_port()))


def test_lapor_kejadian_mencatat_satu_baris_log(caplog):
    from cctvai.store import Event

    camera = CAMERAS[0]
    start = datetime(2026, 12, 17, 8, 0, 0)
    found = Event(1, "depan", "orang", start, start, None, 0.7, None)
    with caplog.at_level(logging.INFO, logger="cctvai.dashboard"):
        report_event(camera, Change("mulai", "orang", 0.0, 0.7), found)
    assert len(caplog.records) == 1 and camera.name in caplog.text and "Kejadian mulai" in caplog.text
