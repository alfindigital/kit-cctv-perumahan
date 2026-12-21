"""Perintah jalan sungguhan: kamera tiruan, hub dengan WebRTC, perekam, deteksi dengan model ringan, alarm, bot, dan dashboard."""
from __future__ import annotations

import dataclasses
import shutil
import threading
import time
from datetime import datetime

import httpx
import pytest

from cctvai.config import DashboardConfig, DetectConfig, RecordConfig, TelegramConfig
from cctvai.hub import port_open
from cctvai.models import model_path
from cctvai.runner import run_all
from cctvai.sender import TelegramSender
from cctvai.simulator import SAMPLE_VIDEO
from cctvai.store import SKIPPED, Store
from fake_telegram import FakeTelegram
from helpers import CameraRig, fake_token, free_port, kit_config

pytestmark = pytest.mark.integrasi

OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
OWNER_USER = {"id": 111, "is_bot": False, "first_name": "Budi"}
ARCHIVE = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}
ALARM = {"id": -1009876543210, "type": "supergroup", "title": "Alarm"}
WAIT_SECONDS = 150.0


def closed_around_now() -> tuple[int, int]:
    """Jam tutup yang mencakup jam sekarang (satu jam ke belakang, dua jam ke depan), benar juga di sekitar tengah malam."""
    now = datetime.now()
    minute = now.hour * 60 + now.minute
    return (minute - 60) % 1440, (minute + 120) % 1440


def eventually(condition, timeout: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    return bool(condition())


def install_model(data_dir, model_ready) -> None:
    target = model_path(data_dir, "ringan")
    target.parent.mkdir(parents=True)
    shutil.copyfile(model_path(model_ready, "ringan"), target)


class Running:
    """run_all di utas sendiri, seperti perintah jalan, sampai stop disetel."""

    def __init__(self, config, rig: CameraRig, fake: FakeTelegram) -> None:
        self.config = config
        self.rig = rig
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self.counts: dict[str, int] | None = None
        self.fake = fake
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{config.dashboard.port}", trust_env=False, timeout=15.0)

    def _run(self) -> None:
        try:
            self.counts = run_all(
                self.config,
                self.stop,
                hub_port=self.rig.hub_port,
                webrtc=self.rig.webrtc,
                sender_factory=lambda token: TelegramSender(token, base_url=self.fake.base_url),
                free_bytes=lambda folder: 100 * 1024**3,
            )
        except BaseException as exc:
            self.error = exc

    def __enter__(self) -> "Running":
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop.set()
        self.thread.join(timeout=90)
        self.client.close()

    def alive(self) -> bool:
        assert self.error is None, f"jalan berhenti dengan galat: {self.error!r}"
        return True

    def camera_online(self) -> bool:
        try:
            return bool(self.client.get("/api/status").json()["cameras"][0]["online"])
        except httpx.TransportError:
            return False

    def dashboard_ok(self) -> bool:
        self.alive()
        try:
            return self.client.get("/api/status").status_code == 200
        except httpx.TransportError:
            return False


def make_config(rig: CameraRig, upload_mode: str, camera=None):
    base = kit_config(
        rig.data_dir,
        cameras=(camera or rig.camera,),
        detect=DetectConfig(closed_hours=closed_around_now()),
        dashboard=DashboardConfig(port=free_port()),
    )
    return dataclasses.replace(
        base,
        telegram=TelegramConfig(fake_token(), OWNER["id"], ARCHIVE["id"], ALARM["id"], None),
        record=RecordConfig(clip_seconds=10, upload_mode=upload_mode),
    )


def texts_to(fake: FakeTelegram, chat_id: int) -> list[str]:
    return [call["fields"]["text"] for call in fake.sent("sendMessage") if call["fields"]["chat_id"] == str(chat_id)]


def test_jalan_mengirim_klip_alarm_dan_menjawab_perintah_lalu_menutup_semua_port(tools_ready, model_ready, tmp_path):
    fake = FakeTelegram(fake_token(), [OWNER, ARCHIVE, ALARM])
    rig = CameraRig(tmp_path / "data", video=SAMPLE_VIDEO, webrtc=True)
    config = make_config(rig, "semua")
    install_model(config.data_dir, model_ready)
    try:
        rig.start_camera()
        with Running(config, rig, fake) as running:
            assert eventually(running.dashboard_ok, 90.0), "dashboard tidak menjawab"
            assert eventually(lambda: running.dashboard_ok() and running.camera_online()), "deteksi belum tersambung"
            fake.add_message(OWNER, "/status", sender=OWNER_USER)
            fake.add_message(OWNER, "/id", sender=OWNER_USER)
            assert eventually(lambda: running.alive() and any("cctvai 0.3.0" in text for text in texts_to(fake, 111)))
            assert any("ID chat ini: 111" in text for text in texts_to(fake, 111))
            status = next(text for text in texts_to(fake, 111) if "cctvai 0.3.0" in text)
            assert "Kamera Depan" in status and "deteksi tersambung" in status and status.isascii()

            assert eventually(lambda: running.alive() and fake.sent("sendVideo")), "klip belum terkirim"
            assert {call["fields"]["chat_id"] for call in fake.sent("sendVideo")} == {str(ARCHIVE["id"])}
            # Video contoh berisi orang sejak detik 12, dan jam tutup mencakup jam sekarang: alarm foto ke chat_alarm.
            assert eventually(lambda: running.alive() and fake.sent("sendPhoto")), "alarm belum terkirim"
            alarm = fake.sent("sendPhoto")[0]["fields"]
            assert alarm["chat_id"] == str(ALARM["id"])
            assert "Ada orang di Kamera Depan" in alarm["caption"] and "jam tutup" in alarm["caption"]
            assert running.client.get("/api/status").status_code == 200
        assert running.error is None
        assert not running.thread.is_alive()
        assert running.counts is not None
        assert not port_open(rig.hub_port)
        assert not port_open(config.dashboard.port)
        assert not port_open(rig.webrtc.http_port)
    finally:
        rig.close()
        fake.close()


def test_mode_kejadian_klip_tanpa_kejadian_dilewati_dan_tidak_dikirim(tools_ready, model_ready, tmp_path):
    fake = FakeTelegram(fake_token(), [OWNER, ARCHIVE, ALARM])
    # Tanpa video contoh kamera tiruan menayangkan pola uji, yang tidak pernah dikenali sebagai kejadian.
    rig = CameraRig(tmp_path / "data", webrtc=True)
    config = make_config(rig, "kejadian")
    install_model(config.data_dir, model_ready)
    try:
        rig.start_camera()
        with Running(config, rig, fake) as running:
            assert eventually(running.dashboard_ok, 90.0), "dashboard tidak menjawab"

            def skipped() -> int:
                running.alive()
                store = Store(config.data_dir / "cctvai.db")
                try:
                    return store.counts().get(SKIPPED, 0)
                finally:
                    store.close()

            assert eventually(lambda: skipped() >= 1), "klip tanpa kejadian belum dilewati"
            assert fake.sent("sendVideo") == []
            assert fake.sent("sendPhoto") == []
        assert running.error is None
        assert not port_open(rig.hub_port) and not port_open(config.dashboard.port)
    finally:
        rig.close()
        fake.close()
