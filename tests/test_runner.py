"""Tes perintah jalan tanpa FFmpeg, MediaMTX, dan model: semua bagian berat diganti tiruan."""
from __future__ import annotations

import dataclasses
import socket
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from cctvai import cli, dashboard, runner
from cctvai.config import CameraConfig, DashboardConfig, RecordConfig, TelegramConfig
from cctvai.detect_loop import CameraStatus
from cctvai.errors import KitError
from cctvai.hub import WebrtcOptions
from cctvai.recap import HEARTBEAT_KEY, LAST_RECAP_KEY, unmonitored
from cctvai.runner import RecapClock, run_all, snapshot, status_text
from cctvai.sender import ChatInfo, TelegramSender
from cctvai.store import HELD, NEW, SENT, Store
from fake_telegram import FakeTelegram
from helpers import fake_token, free_port, free_udp_port, kit_config

OWNER_CHAT = {"id": 111, "type": "private", "first_name": "Budi"}
OWNER_USER = {"id": 111, "is_bot": False, "first_name": "Budi"}
ARCHIVE_CHAT = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}
FRONT = CameraConfig(key="depan", name="Kamera Depan", rtsp_main="rtsp://192.168.1.50:554/utama")
BACK = CameraConfig(key="dapur", name="Dapur", rtsp_main="rtsp://192.168.1.51:554/utama", rtsp_small="rtsp://192.168.1.51:554/kecil")
NOON = datetime(2026, 12, 19, 12, 0, 0)
DEAD_PROBLEM = "Model deteksi belum terpasang. Jalankan dulu: python -m cctvai pasang"


def wait_until(condition, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def make_config(tmp_path, cameras=(FRONT,), owner=111, upload_mode="semua", port=None):
    base = kit_config(tmp_path / "data", cameras=cameras, dashboard=DashboardConfig(port=port or free_port()))
    return dataclasses.replace(
        base,
        telegram=TelegramConfig(fake_token(), owner, ARCHIVE_CHAT["id"], None, None),
        record=RecordConfig(upload_mode=upload_mode),
    )


# ---------------------------------------------------------------- status_text


def full_status(config=None, **changes):
    config = config or kit_config(Path("x") / "data", cameras=(FRONT, BACK))
    args = dict(
        config=config,
        now=datetime(2026, 12, 19, 14, 35),
        started_at=datetime(2026, 12, 19, 12, 30),
        recording={"depan": True, "dapur": False},
        detection={
            "depan": CameraStatus(online=True, frames=10, last_frame_at=1.0),
            "dapur": CameraStatus(online=False, frames=0, last_frame_at=None),
        },
        counts_today={"depan": {"motor": 2, "zebra": 1, "mobil": 4, "orang": 3}, "dapur": {}},
        clip_counts={NEW: 3, HELD: 2, SENT: 40},
        free_gb=123.456,
        last_recap=datetime(2026, 12, 18, 22, 0),
        next_recap=datetime(2026, 12, 19, 22, 0),
    )
    args.update(changes)
    return status_text(**args)


def test_status_memuat_versi_dan_lama_berjalan():
    text = full_status()
    assert text.splitlines()[0] == "cctvai 0.3.0"
    assert "Lama berjalan: 2 jam 5 menit" in text


def test_status_per_kamera_memuat_merekam_deteksi_dan_kejadian_per_kelas():
    lines = full_status().splitlines()
    front = next(line for line in lines if "Kamera Depan" in line)
    kitchen = next(line for line in lines if "Dapur" in line)
    assert "merekam ya" in front and "deteksi tersambung" in front
    assert "kejadian hari ini: orang 3, mobil 4, motor 2, zebra 1" in front
    assert "merekam tidak" in kitchen and "deteksi terputus" in kitchen
    assert "belum ada kejadian hari ini" in kitchen


def test_status_deteksi_mati_menyebut_sebab():
    text = full_status(detection=None, detection_problem=DEAD_PROBLEM)
    assert text.count("deteksi mati") == 2
    assert f"Deteksi mati: {DEAD_PROBLEM}" in text


def test_status_antrean_ditahan_hanya_bila_ada():
    assert "Antrean unggah: 3 klip menunggu, 2 ditahan." in full_status()
    assert "Antrean unggah: 0 klip menunggu." in full_status(clip_counts={SENT: 5})


def test_status_disk_dan_rekap():
    text = full_status()
    assert "Sisa disk: 123.5 GB." in text
    assert "Rekap terjadwal terakhir: 18 Des 22:00. Berikutnya: 19 Des 22:00." in text
    unknown = full_status(free_gb=None, last_recap=None)
    assert "Sisa disk: tidak diketahui." in unknown
    assert "terakhir: belum pernah." in unknown


def test_status_menutup_dengan_penjelasan_jumlah_kejadian():
    text = full_status()
    assert text.splitlines()[-1] == (
        "Hitungan di atas adalah jumlah kejadian, bukan jumlah orang atau kendaraan yang berbeda."
    )


def test_status_ascii_dan_nama_aneh_disamarkan():
    cameras = (dataclasses.replace(FRONT, name="Teras \u00e9\u00e8 \u2014 depan"),)
    config = kit_config(Path("x") / "data", cameras=cameras)
    text = full_status(config=config, recording={"depan": True}, detection=None, counts_today={})
    assert text.isascii()


def test_status_dipotong_di_bawah_empat_ribu_karakter():
    cameras = tuple(dataclasses.replace(FRONT, key=f"k{n}", name=f"Kamera nomor {n} " + "x" * 60) for n in range(80))
    config = kit_config(Path("x") / "data", cameras=cameras)
    text = full_status(config=config, recording={}, detection=None, counts_today={})
    assert len(text) < 4000
    assert "kamera lain" in text
    assert text.splitlines()[-1].startswith("Hitungan di atas")


# ---------------------------------------------------------------- RecapClock


def test_recap_clock_mulai_di_jadwal_berikutnya_dan_jatuh_tempo_tepat_di_jam_rekap():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    assert clock.next_at == datetime(2026, 12, 19, 22, 0)
    assert not clock.due(datetime(2026, 12, 19, 21, 59, 59))
    assert clock.due(datetime(2026, 12, 19, 22, 0, 0))
    assert clock.due(datetime(2026, 12, 20, 3, 0))


def test_recap_clock_dibuat_sesudah_jam_rekap_menunggu_besok():
    assert RecapClock(22 * 60, datetime(2026, 12, 19, 23, 0)).next_at == datetime(2026, 12, 20, 22, 0)
    assert RecapClock(22 * 60, datetime(2026, 12, 19, 22, 0)).next_at == datetime(2026, 12, 20, 22, 0)


def test_recap_clock_sukses_maju_ke_hari_berikutnya():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    clock.done(True, datetime(2026, 12, 19, 22, 0, 5))
    assert clock.next_at == datetime(2026, 12, 20, 22, 0)
    assert not clock.due(datetime(2026, 12, 20, 21, 0))


def test_recap_clock_gagal_dicoba_lagi_sepuluh_menit_kemudian():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    now = datetime(2026, 12, 19, 22, 0, 30)
    clock.done(False, now)
    assert clock.next_at == now + timedelta(minutes=10)
    assert not clock.due(now + timedelta(minutes=9))
    assert clock.due(now + timedelta(minutes=10))


def test_recap_clock_berhenti_mencoba_dua_belas_jam_sesudah_gagal_pertama_lalu_ke_jadwal_berikutnya():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    clock.done(False, datetime(2026, 12, 19, 22, 0, 30))
    # Percobaan berikutnya (now + 10 menit) masih di dalam 12 jam sejak gagal pertama 22:00:30: coba lagi.
    clock.done(False, datetime(2026, 12, 20, 9, 49))
    assert clock.next_at == datetime(2026, 12, 20, 9, 59)
    # Percobaan berikutnya jatuh sesudah 10:00:30 (12 jam sejak gagal pertama): menyerah, tunggu jadwal berikutnya.
    clock.done(False, datetime(2026, 12, 20, 9, 55))
    assert clock.next_at == datetime(2026, 12, 20, 22, 0)


def test_recap_clock_sesudah_menyerah_jadwal_berikutnya_mendapat_dua_belas_jam_baru():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    clock.done(False, datetime(2026, 12, 19, 22, 0, 30))
    clock.done(False, datetime(2026, 12, 20, 9, 55))
    clock.done(False, datetime(2026, 12, 20, 22, 5))
    assert clock.next_at == datetime(2026, 12, 20, 22, 15)


def test_recap_clock_gagal_pertama_sesudah_komputer_tidur_lama_tetap_dicoba_lagi():
    clock = RecapClock(22 * 60, datetime(2026, 12, 19, 10, 0))
    # Komputer tidur dari 21:00 sampai 11:00 besoknya; rekap yang tertunda gagal saat bangun karena internet belum siap.
    clock.done(False, datetime(2026, 12, 20, 11, 0))
    assert clock.next_at == datetime(2026, 12, 20, 11, 10)


def test_recap_clock_jadwal_terlewat_saat_jalan_tidak_berjalan_langsung_jatuh_tempo():
    # Rekap terakhir 18 Des 22:00, jalan baru dinyalakan 20 Des 08:00: rekap 19 Des 22:00 terlewat, dikirim sekarang.
    now = datetime(2026, 12, 20, 8, 0)
    clock = RecapClock(22 * 60, now, last_recap=datetime(2026, 12, 18, 22, 0, 3))
    assert clock.due(now)
    clock.done(True, now)
    assert clock.next_at == datetime(2026, 12, 20, 22, 0)


def test_recap_clock_tanpa_jadwal_terlewat_menunggu_jadwal_berikutnya():
    now = datetime(2026, 12, 20, 8, 0)
    # Rekap semalam (19 Des 22:00, terkirim beberapa detik sesudahnya) tidak terlewat.
    assert RecapClock(22 * 60, now, last_recap=datetime(2026, 12, 19, 22, 0, 3)).next_at == datetime(2026, 12, 20, 22, 0)
    # Tanpa acuan (jalan belum pernah menyala penuh): rekap pertama menunggu jadwal (rentangnya 24 jam terakhir).
    assert RecapClock(22 * 60, now, last_recap=None).next_at == datetime(2026, 12, 20, 22, 0)


# ---------------------------------------------------------------- snapshot


class Completed:
    def __init__(self, returncode=0, stdout=b"\xff\xd8jpeg"):
        self.returncode = returncode
        self.stdout = stdout


def test_snapshot_memakai_jalur_utama_dan_batas_waktu(monkeypatch):
    seen = {}

    def fake_run(command, **options):
        seen.update(command=command, options=options)
        return Completed()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    assert snapshot(FRONT, 7777, ffmpeg="ffmpeg-uji") == b"\xff\xd8jpeg"
    command = seen["command"]
    assert command[0] == "ffmpeg-uji"
    assert command[command.index("-i") + 1] == "rtsp://127.0.0.1:7777/depan"
    assert command[command.index("-frames:v") + 1] == "1"
    assert command[-1] == "pipe:1" and "image2pipe" in command and "mjpeg" in command
    assert "-nostdin" in command and "tcp" in command
    assert seen["options"]["timeout"] == 15.0


def test_snapshot_memakai_jalur_kecil_bila_ada(monkeypatch):
    seen = {}
    monkeypatch.setattr(runner.subprocess, "run", lambda command, **options: seen.update(command=command) or Completed())
    snapshot(BACK, 7777, ffmpeg="ffmpeg-uji")
    assert seen["command"][seen["command"].index("-i") + 1] == "rtsp://127.0.0.1:7777/dapur-kecil"


@pytest.mark.parametrize("result", [Completed(returncode=1), Completed(stdout=b"")])
def test_snapshot_gagal_menyebut_nama_kamera(monkeypatch, result):
    monkeypatch.setattr(runner.subprocess, "run", lambda command, **options: result)
    with pytest.raises(KitError) as caught:
        snapshot(BACK, 7777, ffmpeg="ffmpeg-uji")
    assert "Dapur" in str(caught.value)


def test_snapshot_kehabisan_waktu_menyebut_nama_kamera(monkeypatch):
    def slow(command, **options):
        raise runner.subprocess.TimeoutExpired(command, 15.0)

    monkeypatch.setattr(runner.subprocess, "run", slow)
    with pytest.raises(KitError) as caught:
        snapshot(FRONT, 7777, ffmpeg="ffmpeg-uji")
    assert "Kamera Depan" in str(caught.value) and "15" in str(caught.value)


# ---------------------------------------------------------------- bagian tiruan untuk run_all


class LoggingSender(TelegramSender):
    order: list[str] = []

    def close(self) -> None:
        self.order.append("sender.close")
        super().close()


class StubSender:
    """Pengirim tiruan tanpa jaringan dan tanpa pustaka Telegram (membuat pengirim sungguhan butuh beberapa detik)."""

    order: list[str] = []

    def check(self):
        return "@uji_bot"

    def chat_info(self, chat_id):
        return ChatInfo(chat_id, "private", "Uji")

    def send_message(self, chat_id, text):
        pass

    def send_photo(self, chat_id, photo, caption="", filename="foto.jpg"):
        pass

    def close(self):
        self.order.append("sender.close")


class LoggingStore(Store):
    order: list[str] = []

    def close(self) -> None:
        self.order.append("store.close")
        super().close()


class FakeProcess:
    def __init__(self, order):
        self.order = order

    def stop(self, timeout=10.0):
        self.order.append("hub.stop")


class Stage:
    """Mengganti hub, perekam, deteksi, dan bagian web dengan tiruan yang mencatat urutan panggilan."""

    def __init__(self, monkeypatch, tmp_path):
        self.order: list[str] = []
        self.hub_calls: list[dict] = []
        self.detection_load_error: KitError | None = None
        self.detection: FakeDetection | None = None
        self.recording: FakeRecording | None = None
        self.parts = None
        self.policy_args: dict = {}
        self.uploader_args: dict = {}
        self.dashboard_error: KitError | None = None
        self.recap_runs: list[tuple] = []
        self.recap_notes: list[str | None] = []
        self.detection_states: dict = {}
        self.final_status: dict | None = None
        self.recap_error: Exception | None = None
        self.clocks: list = []
        self.telegram = FakeTelegram(fake_token(), [OWNER_CHAT, ARCHIVE_CHAT])
        self.now = [NOON]
        stage = self
        order = self.order
        LoggingSender.order = order
        StubSender.order = order
        LoggingStore.order = order
        self.use_telegram = False
        self.real_port_open = (runner.port_open, runner.udp_port_free, dashboard.port_open)

        def start_hub(data_dir, cameras, port=0, mediamtx=None, webrtc=None):
            stage.hub_calls.append({"port": port, "webrtc": webrtc})
            order.append("hub.start")
            return FakeProcess(order)

        class Detection:
            def __init__(self, config, store, hub_port=0, on_event=None):
                stage.detection = self
                self.on_event = on_event
                self.images: dict = {}
                self.states: dict = dict(stage.detection_states)

            def load(self):
                order.append("detection.load")
                if stage.detection_load_error is not None:
                    raise stage.detection_load_error

            def start(self):
                order.append("detection.start")

            def stop(self):
                order.append("detection.stop")

            def status(self):
                return self.states

            def latest_image(self, key):
                return self.images.get(key)

        class Recording:
            def __init__(self, config, store, uploader, hub_port=0, probe_fn=None):
                stage.recording = self
                self.started = False
                self.stopped = False
                self.rounds = 0
                self.up = True

            def start(self):
                order.append("recording.start")
                self.started = True

            def run_round(self):
                order.append("recording.round")
                self.rounds += 1

            def recording(self, key):
                return self.up

            def stop(self):
                order.append("recording.stop")
                self.stopped = True

            def finish(self):
                order.append("recording.finish")

        class Streams:
            def __init__(self, cameras, hub_port=0):
                pass

            def start(self):
                order.append("streams.start")

            def stop(self):
                order.append("streams.stop")

        class Ptz:
            def __init__(self, cameras):
                pass

            def close(self):
                order.append("ptz.close")

        class Dashboard:
            def __init__(self, parts, settings):
                stage.parts = parts

            def start(self):
                order.append("dashboard.start")
                if stage.dashboard_error is not None:
                    raise stage.dashboard_error

            def stop(self):
                order.append("dashboard.stop")

        class Bot:
            def __init__(self, sender, owner_id, handlers):
                stage.bot = self
                self.handlers = handlers
                self.owner_id = owner_id

            def start(self):
                order.append("bot.start")

            def stop(self):
                order.append("bot.stop")

        class OutboxSpy(runner.Outbox):
            def start(self):
                order.append("outbox.start")
                super().start()

            def flush_once(self):
                order.append("outbox.flush")
                return super().flush_once()

            def stop(self):
                order.append("outbox.stop")
                super().stop()

        class PolicySpy(runner.EventUploadPolicy):
            def __init__(self, store, clip_seconds, detection_status, recap_since, clock=None):
                stage.policy_args = {"detection_status": detection_status}
                super().__init__(store, clip_seconds, detection_status, recap_since, clock)

            def detection_stopped(self, last_status):
                order.append("policy.detection_stopped")
                stage.final_status = dict(last_status)
                super().detection_stopped(last_status)

        class UploaderSpy(runner.Uploader):
            def __init__(self, *args, **kwargs):
                stage.uploader_args = kwargs
                super().__init__(*args, **kwargs)

        class RecapSpy:
            def __init__(self, config, store, sender, clock=None, note=None):
                self.sender = sender
                stage.recap_notes.append(note)

            def run(self, chat_id, scheduled):
                stage.recap_runs.append((chat_id, scheduled, threading.current_thread().name))
                if stage.recap_error is not None:
                    raise stage.recap_error

        class ClockSpy(RecapClock):
            def __init__(self, at_minutes, now, last_recap=None):
                super().__init__(at_minutes, now, last_recap=last_recap)
                self.last_recap = last_recap
                self.results: list[tuple[bool, datetime]] = []
                stage.clocks.append(self)

            def done(self, success, now):
                self.results.append((success, now))
                super().done(success, now)

        self.bot = None
        self.recap_spy = RecapSpy
        monkeypatch.setattr(runner, "start_hub", start_hub)
        monkeypatch.setattr(runner, "DetectionService", Detection)
        monkeypatch.setattr(runner, "RecordingService", Recording)
        monkeypatch.setattr(runner, "WebStreams", Streams)
        monkeypatch.setattr(runner, "PtzPool", Ptz)
        monkeypatch.setattr(runner, "DashboardServer", Dashboard)
        monkeypatch.setattr(runner, "BotCommands", Bot)
        monkeypatch.setattr(runner, "Outbox", OutboxSpy)
        monkeypatch.setattr(runner, "EventUploadPolicy", PolicySpy)
        monkeypatch.setattr(runner, "Uploader", UploaderSpy)
        monkeypatch.setattr(runner, "Store", LoggingStore)
        monkeypatch.setattr(runner, "LOOP_SECONDS", 0.05)
        monkeypatch.setattr(runner, "RecapClock", ClockSpy)
        self.monkeypatch = monkeypatch
        # Memeriksa port yang kosong di Windows memakan setengah detik; tes yang butuh pemeriksaan nyata memintanya.
        monkeypatch.setattr(runner, "port_open", lambda port, host="127.0.0.1": False)
        monkeypatch.setattr(runner, "udp_port_free", lambda port, host="127.0.0.1": True)
        monkeypatch.setattr(dashboard, "port_open", lambda port, host="127.0.0.1": False)

    def real_ports(self):
        self.monkeypatch.setattr(runner, "port_open", self.real_port_open[0])
        self.monkeypatch.setattr(runner, "udp_port_free", self.real_port_open[1])
        self.monkeypatch.setattr(dashboard, "port_open", self.real_port_open[2])

    def real_telegram(self):
        self.use_telegram = True

    def fake_recap_service(self):
        self.monkeypatch.setattr(runner, "RecapService", self.recap_spy)

    def factory(self, token):
        if not self.use_telegram:
            return StubSender()
        return LoggingSender(token, base_url=self.telegram.base_url)

    def run(self, config, duration=0.4, stop=None, **options):
        options.setdefault("webrtc", WebrtcOptions(http_port=free_port(), udp_port=free_udp_port()))
        return run_all(
            config,
            stop or threading.Event(),
            hub_port=free_port(),
            duration=duration,
            sender_factory=self.factory,
            clock=lambda: self.now[0],
            free_bytes=lambda folder: 50 * 1024**3,
            **options,
        )

    def close(self):
        self.telegram.close()


@pytest.fixture
def stage(monkeypatch, tmp_path):
    made = Stage(monkeypatch, tmp_path)
    yield made
    made.close()


@pytest.fixture
def listening():
    """Port yang sedang didengarkan program lain."""
    sockets = []

    def occupy() -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        sockets.append(sock)
        return sock.getsockname()[1]

    yield occupy
    for sock in sockets:
        sock.close()


# ---------------------------------------------------------------- penolakan awal


def test_tanpa_chat_pemilik_ditolak_sebelum_apa_pun_menyala(stage, tmp_path):
    stage.real_telegram()
    config = make_config(tmp_path, owner=None)
    with pytest.raises(KitError) as caught:
        stage.run(config)
    assert "chat_pemilik" in str(caught.value)
    assert stage.hub_calls == [] and stage.order == []
    assert not (config.data_dir / "cctvai.db").exists()
    assert stage.telegram.calls == []


def test_port_dashboard_terpakai_ditolak_sebelum_hub_menyala(stage, tmp_path, listening):
    stage.real_ports()
    stage.real_telegram()
    config = make_config(tmp_path, port=listening())
    with pytest.raises(KitError) as caught:
        stage.run(config)
    assert "[dashboard] port" in str(caught.value)
    assert stage.hub_calls == [] and stage.order == []
    assert not (config.data_dir / "cctvai.db").exists()
    assert stage.telegram.calls == []


def test_port_hub_terpakai_ditolak_sebelum_apa_pun_menyala(stage, tmp_path, listening):
    stage.real_ports()
    config = make_config(tmp_path)
    busy = listening()
    with pytest.raises(KitError) as caught:
        run_all(
            config,
            threading.Event(),
            hub_port=busy,
            webrtc=WebrtcOptions(http_port=free_port(), udp_port=free_udp_port()),
            sender_factory=stage.factory,
        )
    assert f"Port {busy}" in str(caught.value)
    assert stage.hub_calls == [] and stage.order == []
    assert not (config.data_dir / "cctvai.db").exists()


def test_tanpa_kamera_atau_token_ditolak_lebih_dulu(stage, tmp_path):
    with pytest.raises(KitError):
        stage.run(make_config(tmp_path, cameras=()))
    assert stage.order == []


@pytest.mark.parametrize("field, key", [("chat_alarm", "chat_alarm"), ("chat_recap", "chat_rekap")])
def test_chat_alarm_atau_rekap_salah_ditolak_sebelum_hub_menyala(stage, tmp_path, field, key):
    stage.real_telegram()
    base = make_config(tmp_path)
    config = dataclasses.replace(base, telegram=dataclasses.replace(base.telegram, **{field: -1009999999999}))
    with pytest.raises(KitError) as caught:
        stage.run(config)
    assert f"[telegram] {key} = -1009999999999" in str(caught.value)
    assert stage.hub_calls == []


def test_chat_alarm_dan_rekap_diperiksa_saat_mulai(stage, tmp_path):
    stage.real_telegram()
    alarm_chat = {"id": -1002222222222, "type": "group", "title": "Alarm Toko"}
    recap_chat = {"id": -1003333333333, "type": "group", "title": "Rekap Toko"}
    stage.telegram.chats.update({alarm_chat["id"]: alarm_chat, recap_chat["id"]: recap_chat})
    base = make_config(tmp_path)
    config = dataclasses.replace(
        base, telegram=dataclasses.replace(base.telegram, chat_alarm=alarm_chat["id"], chat_recap=recap_chat["id"])
    )
    stage.run(config)
    checked = {int(call["fields"]["chat_id"]) for call in stage.telegram.sent("getChat")}
    assert {alarm_chat["id"], recap_chat["id"]} <= checked
    assert stage.hub_calls != []


# ---------------------------------------------------------------- model gagal dimuat


def test_model_gagal_dimuat_pemilik_dikabari_dan_perekam_tetap_jalan(stage, tmp_path):
    stage.real_telegram()
    stage.detection_load_error = KitError(DEAD_PROBLEM)
    config = make_config(tmp_path, upload_mode="kejadian")
    counts = stage.run(config)
    assert counts == {}
    expected = (
        f"Deteksi mati: {DEAD_PROBLEM}. Rekaman dan unggahan tetap jalan, tetapi alarm tidak berjalan dan rekap "
        "tidak memuat kejadian baru sampai masalahnya dibereskan."
    )
    texts = [(call["fields"]["chat_id"], call["fields"]["text"]) for call in stage.telegram.sent("sendMessage")]
    assert texts == [("111", expected)]
    assert stage.recording.started and stage.recording.rounds > 0
    assert "detection.start" not in stage.order
    # Mode kejadian tanpa deteksi: kebijakan tidak menunggu deteksi, jadi semua klip dikirim (Ruling 15).
    assert stage.policy_args["detection_status"] is None
    assert stage.uploader_args["choose"] is not None
    assert stage.parts.detection is None and stage.parts.detection_problem == DEAD_PROBLEM


@pytest.mark.parametrize(
    "load_error, note",
    [
        (None, None),
        (
            KitError(DEAD_PROBLEM),
            f"Deteksi mati: {DEAD_PROBLEM}. Kejadian sejak jalan dinyalakan tidak tercatat, jadi rekap ini belum "
            "lengkap.",
        ),
    ],
    ids=["model_hidup", "model_gagal"],
)
def test_rekap_menyebut_deteksi_mati_supaya_tidak_dikira_aman(stage, tmp_path, load_error, note):
    stage.fake_recap_service()
    stage.detection_load_error = load_error
    stage.run(make_config(tmp_path))
    # Rekap terjadwal dan rekap lewat /rekap sama-sama membawa baris keadaan itu.
    assert stage.recap_notes == [note, note]


def test_jalan_yang_gagal_menyala_tidak_mengirim_kabar_deteksi_mati(stage, tmp_path):
    stage.real_telegram()
    stage.detection_load_error = KitError(DEAD_PROBLEM)
    stage.dashboard_error = KitError("Dashboard tidak bisa dibuka di port 1.")
    with pytest.raises(KitError):
        stage.run(make_config(tmp_path))
    # Kabar "rekaman dan unggahan tetap jalan" salah bila jalan berhenti; galatnya sudah tampil di layar.
    assert stage.telegram.sent("sendMessage") == []


def test_model_gagal_tidak_memasang_alarm(stage, tmp_path):
    stage.detection_load_error = KitError(DEAD_PROBLEM)
    stage.run(make_config(tmp_path))
    assert stage.detection is not None and "detection.start" not in stage.order


def test_model_hidup_deteksi_dinyalakan_dan_pilihan_hanya_pada_mode_kejadian(stage, tmp_path):
    stage.run(make_config(tmp_path, upload_mode="semua"))
    assert "detection.start" in stage.order
    assert stage.uploader_args["choose"] is None
    assert stage.uploader_args["hold"] is not None
    assert stage.uploader_args["notify_fn"] is not None
    assert stage.policy_args["detection_status"] is not None
    assert stage.parts.detection is stage.detection and stage.parts.detection_problem is None


def test_mode_kejadian_dengan_deteksi_hidup_memakai_pilihan(stage, tmp_path):
    stage.run(make_config(tmp_path, upload_mode="kejadian"))
    assert stage.uploader_args["choose"] is not None
    assert stage.policy_args["detection_status"] is not None


# ---------------------------------------------------------------- urutan nyala dan tutup


def positions(order, *names):
    return [order.index(name) for name in names]


def test_urutan_penyalaan(stage, tmp_path):
    stage.run(make_config(tmp_path))
    found = positions(
        stage.order,
        "outbox.start",
        "detection.load",
        "hub.start",
        "recording.start",
        "detection.start",
        "streams.start",
        "dashboard.start",
        "bot.start",
    )
    assert found == sorted(found)


def test_urutan_penutupan_lengkap(stage, tmp_path):
    stage.run(make_config(tmp_path))
    closing = [
        "bot.stop",
        "dashboard.stop",
        "ptz.close",
        "streams.stop",
        "policy.detection_stopped",
        "detection.stop",
        "recording.stop",
        "recording.finish",
        "hub.stop",
        "outbox.flush",
        "outbox.stop",
        "sender.close",
        "sender.close",
        "sender.close",
        "store.close",
    ]
    tail = stage.order[stage.order.index("bot.stop") :]
    assert tail[: len(closing)] == closing
    assert tail[len(closing) :] == []


def test_status_deteksi_terakhir_diserahkan_ke_pilihan_unggah_sebelum_deteksi_berhenti(stage, tmp_path):
    # Klip sisa saat penutupan diputuskan dari kejadian yang tercatat, bukan dikirim semua (janji mode kejadian).
    stage.detection_states = {"depan": CameraStatus(True, 10, 1234.5)}
    stage.run(make_config(tmp_path, upload_mode="kejadian"))
    found = positions(stage.order, "policy.detection_stopped", "detection.stop", "recording.finish")
    assert found == sorted(found)
    assert stage.final_status == {"depan": CameraStatus(True, 10, 1234.5)}


def test_perekam_tidak_menjalankan_putaran_sebelum_start_atau_sesudah_stop(stage, tmp_path):
    stage.run(make_config(tmp_path), duration=0.5)
    rounds = [index for index, name in enumerate(stage.order) if name == "recording.round"]
    assert rounds
    assert min(rounds) > stage.order.index("recording.start")
    assert max(rounds) < stage.order.index("recording.stop")


def test_galat_di_tengah_penyalaan_menutup_yang_sudah_menyala(stage, tmp_path):
    stage.dashboard_error = KitError("Dashboard tidak bisa dibuka di port 1.")
    with pytest.raises(KitError):
        stage.run(make_config(tmp_path))
    assert "bot.start" not in stage.order and "bot.stop" not in stage.order
    closing = ["dashboard.stop", "ptz.close", "streams.stop", "detection.stop", "recording.stop", "recording.finish", "hub.stop"]
    found = positions(stage.order, *closing)
    assert found == sorted(found)
    assert stage.order[-1] == "store.close"
    assert stage.order.count("sender.close") == 3


def test_galat_sebelum_perekam_menyala_tidak_memanggil_finish(stage, tmp_path):
    def broken_hub(data_dir, cameras, port=0, mediamtx=None, webrtc=None):
        raise KitError("MediaMTX tidak mau menyala.")

    stage.monkeypatch.setattr(runner, "start_hub", broken_hub)
    with pytest.raises(KitError):
        stage.run(make_config(tmp_path))
    assert "recording.start" not in stage.order and "recording.finish" not in stage.order
    assert stage.order.count("sender.close") == 3 and stage.order[-1] == "store.close"


def test_stop_dari_luar_menghentikan_jalan(stage, tmp_path):
    stop = threading.Event()
    done = {}

    def work():
        done["counts"] = stage.run(make_config(tmp_path), duration=None, stop=stop)

    thread = threading.Thread(target=work)
    thread.start()
    assert wait_until(lambda: "bot.start" in stage.order)
    stop.set()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert done["counts"] == {}


# ---------------------------------------------------------------- rekap terjadwal


@pytest.mark.parametrize("failing", [False, True])
def test_rekap_terjadwal_dijalankan_sekali_di_utas_rekap_dan_memajukan_jadwal(stage, tmp_path, failing):
    stage.fake_recap_service()
    if failing:
        stage.recap_error = OSError("jaringan putus")
    stage.now[0] = datetime(2026, 12, 19, 21, 59, 50)
    stop = threading.Event()
    thread = threading.Thread(target=lambda: stage.run(make_config(tmp_path), duration=None, stop=stop))
    thread.start()
    try:
        assert wait_until(lambda: "bot.start" in stage.order)
        assert stage.recap_runs == []
        stage.now[0] = datetime(2026, 12, 19, 22, 0, 1)
        clock = lambda: stage.clocks[0]  # noqa: E731
        assert wait_until(lambda: stage.clocks and clock().results)
        time.sleep(0.3)
    finally:
        stop.set()
        thread.join(timeout=15)
    assert stage.recap_runs == [(111, True, "rekap")]
    spy = stage.clocks[0]
    assert spy.results == [(not failing, datetime(2026, 12, 19, 22, 0, 1))]
    if failing:
        assert spy.next_at == datetime(2026, 12, 19, 22, 10, 1)
    else:
        assert spy.next_at == datetime(2026, 12, 20, 22, 0)


def test_rekap_terjadwal_menunggu_sampai_jatuh_tempo(stage, tmp_path):
    stage.fake_recap_service()
    stage.run(make_config(tmp_path), duration=0.5)
    assert stage.recap_runs == [] and stage.clocks[0].results == []


def test_rekap_terlewat_saat_jalan_mati_dikirim_begitu_jalan_menyala(stage, tmp_path):
    stage.fake_recap_service()
    config = make_config(tmp_path)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.data_dir / "cctvai.db")
    try:
        store.set_value(LAST_RECAP_KEY, "2026-12-18T22:00:03")
    finally:
        store.close()
    # Komputer mati sejak sebelum 19 Des 22:00 dan baru menyala 20 Des 08:00.
    stage.now[0] = datetime(2026, 12, 20, 8, 0)
    stage.run(config, duration=0.5)
    assert stage.clocks[0].last_recap == datetime(2026, 12, 18, 22, 0, 3)
    assert stage.recap_runs == [(111, True, "rekap")]


def test_rekap_pertama_yang_terlewat_saat_jalan_mati_dikirim_begitu_jalan_menyala(stage, tmp_path):
    stage.fake_recap_service()
    config = make_config(tmp_path)
    # Jalan pertama kali menyala 19 Des 12:00, lalu dinyalakan ulang 18:00: belum ada jadwal yang lewat.
    stage.run(config, duration=0.3)
    stage.now[0] = datetime(2026, 12, 19, 18, 0)
    stage.run(config, duration=0.3)
    assert stage.recap_runs == []
    # Komputer mati sebelum 19 Des 22:00 dan baru menyala 20 Des 08:00, jadi rekap pertama terlewat.
    stage.now[0] = datetime(2026, 12, 20, 8, 0)
    stage.run(config, duration=0.5)
    assert stage.clocks[2].last_recap == NOON
    assert stage.recap_runs == [(111, True, "rekap")]


def stored(config, read):
    store = Store(config.data_dir / "cctvai.db")
    try:
        return read(store)
    finally:
        store.close()


def test_jalan_mencatat_jam_tidak_terpantau_sejak_detak_terakhir_saat_menyala(stage, tmp_path):
    config = make_config(tmp_path)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    stored(config, lambda store: store.set_value(HEARTBEAT_KEY, "2026-12-19T03:00:00"))
    stage.run(config, duration=0.3)
    assert stored(config, lambda store: unmonitored(store, NOON - timedelta(hours=12), NOON)) == [
        (datetime(2026, 12, 19, 3, 0), NOON)
    ]
    assert stored(config, lambda store: store.get_value(HEARTBEAT_KEY)) == "2026-12-19T12:00:00"


def test_jam_yang_meloncat_saat_jalan_berjalan_dicatat_sebagai_jam_tidak_terpantau(stage, tmp_path):
    stage.monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    config = make_config(tmp_path)
    stop = threading.Event()
    thread = threading.Thread(target=lambda: stage.run(config, duration=None, stop=stop))
    thread.start()
    later = NOON + timedelta(hours=2)
    try:
        assert wait_until(lambda: stored(config, lambda store: store.get_value(HEARTBEAT_KEY)) == "2026-12-19T12:00:00")
        stage.now[0] = later  # komputer tidur dua jam, lalu bangun
        assert wait_until(lambda: stored(config, lambda store: unmonitored(store, NOON, later)) == [(NOON, later)])
    finally:
        stop.set()
        thread.join(timeout=15)


def test_jalan_yang_gagal_menyala_tidak_mencatat_detak(stage, tmp_path):
    stage.dashboard_error = KitError("Dashboard tidak bisa dibuka di port 1.")
    config = make_config(tmp_path)
    with pytest.raises(KitError):
        stage.run(config)
    assert stored(config, lambda store: store.get_value(HEARTBEAT_KEY)) is None


def test_jalan_yang_gagal_menyala_tidak_menjadi_acuan_rekap_susulan(stage, tmp_path):
    stage.fake_recap_service()
    stage.dashboard_error = KitError("Dashboard tidak bisa dibuka di port 1.")
    config = make_config(tmp_path)
    with pytest.raises(KitError):
        stage.run(config)
    stage.dashboard_error = None
    stage.now[0] = datetime(2026, 12, 20, 8, 0)
    stage.run(config, duration=0.3)
    # Jalan belum pernah menyala penuh sebelum ini, jadi rekap pertama menunggu jadwal.
    assert stage.recap_runs == []


def test_catatan_rekap_terakhir_berzona_waktu_dianggap_rusak_dan_jalan_tetap_menyala(stage, tmp_path):
    stage.fake_recap_service()
    config = make_config(tmp_path)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.data_dir / "cctvai.db")
    try:
        store.set_value(LAST_RECAP_KEY, "2026-12-18T22:00:00+07:00")
    finally:
        store.close()
    stage.now[0] = datetime(2026, 12, 20, 8, 0)
    stage.run(config, duration=0.3)
    # Sama seperti recap_since: catatan berzona waktu dianggap rusak, jadi tidak ada rekap susulan.
    assert stage.clocks[0].last_recap is None
    assert stage.recap_runs == []


# ---------------------------------------------------------------- penangan bot


class RunningAll:
    """run_all di utas sendiri, dengan penangan bot sungguhan, sampai tes selesai."""

    def __init__(self, stage: Stage, config) -> None:
        self.stage = stage
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._work, args=(config,))

    def _work(self, config) -> None:
        try:
            self.stage.run(config, duration=None, stop=self.stop)
        except BaseException as exc:
            self.error = exc

    def __enter__(self):
        self.stage.real_telegram()
        self.thread.start()
        assert wait_until(lambda: self.stage.bot is not None and "bot.start" in self.stage.order)
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop.set()
        self.thread.join(timeout=15)
        assert self.error is None, repr(self.error)

    def message(self, name: str):
        from cctvai.sender import IncomingMessage

        handler = self.stage.bot.handlers[name]
        handler(IncomingMessage(1, 111, "private", 111, "/" + name))


def sent_texts(stage: Stage, chat: str = "111") -> list[str]:
    return [call["fields"]["text"] for call in stage.telegram.sent("sendMessage") if call["fields"]["chat_id"] == chat]


def test_penangan_status_menjawab_dengan_data_nyata(stage, tmp_path):
    config = make_config(tmp_path, cameras=(FRONT, BACK))
    with RunningAll(stage, config) as running:
        store = Store(config.data_dir / "cctvai.db")
        try:
            today = datetime(2026, 12, 19, 8, 0)
            store.add_event("depan", "orang", today, 0.9)
            store.add_event("depan", "mobil", today, 0.8)
            store.add_event("depan", "mobil", today + timedelta(minutes=5), 0.8)
            store.add_event("depan", "orang", datetime(2026, 12, 18, 8, 0), 0.9)
            store.set_value(LAST_RECAP_KEY, "2026-12-18T22:00:00")
        finally:
            store.close()
        stage.detection.states = {"depan": CameraStatus(True, 5, 1.0)}
        running.message("status")
    text = sent_texts(stage)[-1]
    assert text.startswith("cctvai 0.3.0")
    front = next(line for line in text.splitlines() if "Kamera Depan" in line)
    assert "merekam ya" in front and "deteksi tersambung" in front
    assert "kejadian hari ini: orang 1, mobil 2" in front
    assert "Sisa disk: 50.0 GB." in text
    assert "terakhir: 18 Des 22:00. Berikutnya: 19 Des 22:00." in text
    assert "Dapur: merekam ya, deteksi mati" in text


def test_penangan_foto_memakai_gambar_segar_atau_snapshot_dan_kamera_gagal_dijawab_teks(stage, tmp_path):
    gudang = dataclasses.replace(FRONT, key="gudang", name="Gudang")
    config = make_config(tmp_path, cameras=(FRONT, BACK, gudang))
    taken = []

    def fake_snapshot(camera, hub_port, ffmpeg=None, timeout=15.0):
        taken.append(camera.key)
        if camera.key == "gudang":
            raise KitError("Foto dari Gudang belum bisa diambil: kamera belum mengirim gambar.")
        return b"\xff\xd8snap"

    stage.monkeypatch.setattr(runner, "snapshot", fake_snapshot)
    with RunningAll(stage, config) as running:
        fresh_at = (NOON - timedelta(seconds=3)).timestamp()
        stale_at = (NOON - timedelta(seconds=60)).timestamp()
        stage.detection.images = {"depan": (b"\xff\xd8fresh", fresh_at), "dapur": (b"\xff\xd8stale", stale_at)}
        running.message("foto")
    photos = stage.telegram.sent("sendPhoto")
    captions = [call["fields"]["caption"] for call in photos]
    assert captions[0] == f"Kamera Depan pukul {datetime.fromtimestamp(fresh_at):%H:%M:%S}"
    assert captions[1] == "Dapur pukul 12:00:00"
    assert len(photos) == 2
    assert taken == ["dapur", "gudang"]
    assert photos[0]["files"]["photo"]["size"] == len(b"\xff\xd8fresh")
    assert any("Foto dari Gudang belum bisa diambil" in text for text in sent_texts(stage))


def test_penangan_foto_tanpa_deteksi_memakai_snapshot(stage, tmp_path):
    stage.detection_load_error = KitError(DEAD_PROBLEM)
    stage.monkeypatch.setattr(runner, "snapshot", lambda camera, hub_port, **options: b"\xff\xd8snap")
    with RunningAll(stage, make_config(tmp_path)) as running:
        running.message("foto")
    assert len(stage.telegram.sent("sendPhoto")) == 1


def test_penangan_rekap_menjawab_dulu_lalu_mengirim_rekap_manual_ke_chat_itu(stage, tmp_path):
    config = make_config(tmp_path)
    with RunningAll(stage, config) as running:
        running.message("rekap")
    texts = sent_texts(stage)
    assert texts[0] == "Sedang menyusun rekap, tunggu sebentar."
    assert any(text.startswith("Rekap CCTV") for text in texts[1:])
    store = Store(config.data_dir / "cctvai.db")
    try:
        # Rekap manual tidak mencuri isi rekap malam (Ruling 6).
        assert store.get_value(LAST_RECAP_KEY) is None
    finally:
        store.close()


def test_penangan_rekap_galat_dibiarkan_naik_supaya_bot_menjawab(stage, tmp_path):
    class Broken:
        def __init__(self, config, store, sender, clock=None, note=None):
            pass

        def run(self, chat_id, scheduled):
            raise OSError("disk penuh")

    stage.monkeypatch.setattr(runner, "RecapService", Broken)
    with RunningAll(stage, make_config(tmp_path)) as running:
        with pytest.raises(OSError):
            running.message("rekap")


def test_bot_dibuat_untuk_pemilik_dengan_tiga_penangan(stage, tmp_path):
    stage.run(make_config(tmp_path))
    assert stage.bot.owner_id == 111
    assert sorted(stage.bot.handlers) == ["foto", "rekap", "status"]


def test_tiga_pengirim_terpisah(stage, tmp_path):
    made = []
    original = stage.factory

    def counting(token):
        made.append(original(token))
        return made[-1]

    stage.factory = counting
    stage.run(make_config(tmp_path))
    assert len(made) == 3 and len({id(sender) for sender in made}) == 3


def test_kabar_pemilik_lewat_antrean_bukan_pengirim_unggah(stage, tmp_path):
    stage.run(make_config(tmp_path))
    notify = stage.uploader_args["notify_fn"]
    assert notify.__self__.owner_chat == 111


# ---------------------------------------------------------------- perintah di CLI


SETTINGS = """[telegram]
token = {token}
chat_pemilik = 111

[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://127.0.0.1:9554/utama
"""


def test_perintah_jalan_terdaftar_dengan_durasi(monkeypatch, tmp_path, capsys):
    seen = {}

    def run_all_stub(config, stop, duration=None):
        seen.update(cameras=[camera.key for camera in config.cameras], duration=duration, stop=stop.is_set())
        return {SENT: 3, NEW: 1, HELD: 1}

    monkeypatch.setattr(runner, "run_all", run_all_stub)
    path = tmp_path / "pengaturan.ini"
    path.write_text(SETTINGS.format(token=fake_token()), encoding="utf-8")
    assert cli.main(["jalan", "--pengaturan", str(path), "--durasi", "30"]) == 0
    assert seen == {"cameras": ["depan"], "duration": 30.0, "stop": False}
    out = capsys.readouterr().out
    assert "terkirim 3" in out and "menunggu kirim 2" in out
    assert out.isascii()


def test_perintah_jalan_ada_di_bantuan_dan_versi_baru(capsys):
    parser = cli.build_parser()
    assert "jalan" in parser.format_help()
    with pytest.raises(SystemExit):
        cli.main(["--versi"])
    assert capsys.readouterr().out.strip() == "cctvai 0.3.0"


def test_perintah_jalan_tanpa_pengaturan_menjelaskan_galatnya(tmp_path, capsys):
    assert cli.main(["jalan", "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 2
    assert capsys.readouterr().err.startswith("Galat: ")

