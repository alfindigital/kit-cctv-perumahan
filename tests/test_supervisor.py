from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from cctvai import cli, supervisor
from cctvai.config import CameraConfig, Config, RecordConfig, TelegramConfig
from cctvai.errors import KitError
from cctvai.probe import StreamInfo
from cctvai.recorder import CLIP_TIME_FORMAT, clips_dir
from cctvai.sender import ChatInfo, SendError
from cctvai.commands import rekam
from cctvai.store import BROKEN, HELD, NEW, SENT, Store
from cctvai.supervisor import CameraWatch, check_writable, finish_last_clip, run_recording
from helpers import fake_token

CLIP = StreamInfo("h264", 1280, 720, 15.0, False, None, 60.0, "avc1")
OWNER, ARCHIVE = 111, -100123
GB = 1024**3


def wait_until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(condition())


def fake_probe(target, timeout_s=10.0):
    return CLIP


class FakeSender:
    def __init__(self, check_error=None, chat_errors=None):
        self.calls = []
        self.videos = []
        self.messages = []
        self.check_error = check_error
        self.chat_errors = dict(chat_errors or {})

    def check(self):
        self.calls.append("check")
        if self.check_error is not None:
            raise self.check_error
        return "@uji_bot"

    def chat_info(self, chat_id):
        self.calls.append(f"chat_info {chat_id}")
        if chat_id in self.chat_errors:
            raise self.chat_errors[chat_id]
        return ChatInfo(chat_id, "private", "Uji")

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.videos.append((chat_id, path.name))

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class FakeProcess:
    def __init__(self, uptime=lambda: 100.0):
        self._uptime = uptime
        self.stopped = 0

    @property
    def uptime(self):
        return self._uptime()

    def stop(self, timeout=10.0):
        self.stopped += 1


@pytest.fixture
def stage(monkeypatch):
    """Ganti hub dan perekam dengan tiruan supaya tes ini tidak butuh FFmpeg maupun MediaMTX."""
    made = {"hub": [], "recorders": {}, "started": [], "uptime": lambda: 100.0, "die_at_start": False}

    def fake_hub(data_dir, cameras, port=8554, mediamtx=None):
        made["hub"].append(FakeProcess())
        return made["hub"][-1]

    def fake_recorder(camera, record, data_dir, hub_port=8554, ffmpeg=None, probe_fn=None, on_restart=None):
        made["recorders"][camera.key] = FakeProcess(lambda: made["uptime"]())
        made["started"].append(made["recorders"][camera.key])
        if made["die_at_start"]:
            on_restart(1, 1.0)
        return made["recorders"][camera.key]

    monkeypatch.setattr(supervisor, "start_hub", fake_hub)
    monkeypatch.setattr(supervisor, "start_recorder", fake_recorder)
    monkeypatch.setattr(supervisor, "LOOP_SECONDS", 0.05)
    return made


def make_config(data_dir: Path, **record) -> Config:
    camera = CameraConfig(key="depan", name="Kamera Depan", rtsp_main="rtsp://192.168.1.50:8554/Streaming/Channels/101")
    telegram = TelegramConfig(fake_token(), OWNER, ARCHIVE, None, None)
    return Config(data_dir.parent / "pengaturan.ini", data_dir, telegram, (camera,), RecordConfig(**record), {})


def make_clips(data_dir: Path, *minutes: int) -> None:
    folder = clips_dir(data_dir, "depan")
    folder.mkdir(parents=True, exist_ok=True)
    for minute in minutes:
        (folder / f"20261217-08{minute:02d}00.mp4").write_bytes(b"x" * 500)


def test_pemantau_kamera_melapor_sekali_saat_putus_dan_sekali_saat_pulih():
    watch = CameraWatch(down_after=300)
    assert watch.update(True, 0) is None
    assert watch.update(False, 10) is None
    assert watch.update(False, 309) is None
    assert watch.update(False, 310) == "down"
    assert watch.update(False, 900) is None
    assert watch.update(True, 1000) == "up"
    assert watch.outage_seconds == 990
    assert watch.update(True, 1010) is None
    assert watch.update(False, 1020) is None
    assert watch.update(True, 1030) is None


def test_folder_data_dibuat_bila_belum_ada(tmp_path):
    folder = tmp_path / "data uji \u00e9" / "dalam"
    check_writable(folder)
    assert folder.is_dir() and list(folder.iterdir()) == []


def test_folder_data_tidak_bisa_ditulisi(tmp_path, stage):
    blocker = tmp_path / "bukan-folder"
    blocker.write_text("x", encoding="utf-8")
    sender = FakeSender()
    with pytest.raises(KitError) as caught:
        run_recording(make_config(blocker / "data"), threading.Event(), sender=sender, probe_fn=fake_probe)
    assert "tidak bisa ditulisi" in str(caught.value) and "folder_data" in str(caught.value)
    assert sender.calls == [] and stage["hub"] == [] and stage["recorders"] == {}


def test_mode_kejadian_ditolak_dengan_petunjuk(tmp_path, stage):
    sender = FakeSender()
    config = make_config(tmp_path / "data", upload_mode="kejadian")
    with pytest.raises(KitError) as caught:
        run_recording(config, threading.Event(), sender=sender, probe_fn=fake_probe)
    assert "mode_unggah = semua" in str(caught.value)
    assert sender.calls == [] and stage["hub"] == []


def test_token_salah_menghentikan_sebelum_merekam(tmp_path, stage):
    sender = FakeSender(check_error=SendError("token", "Token bot ditolak Telegram."))
    with pytest.raises(SendError) as caught:
        run_recording(make_config(tmp_path / "data"), threading.Event(), sender=sender, probe_fn=fake_probe)
    assert caught.value.kind == "token"
    assert stage["hub"] == [] and stage["recorders"] == {}


def test_chat_salah_menyebut_kunci_pengaturan(tmp_path, stage):
    sender = FakeSender(chat_errors={ARCHIVE: SendError("chat", "Telegram tidak menemukan chat tujuan.")})
    with pytest.raises(KitError) as caught:
        run_recording(make_config(tmp_path / "data"), threading.Event(), sender=sender, probe_fn=fake_probe)
    assert "chat_arsip = -100123" in str(caught.value)
    assert stage["hub"] == [] and stage["recorders"] == {}


def test_telegram_tak_terjangkau_tetap_merekam(tmp_path, stage, caplog):
    sender = FakeSender(check_error=SendError("network", "Internet atau Telegram sedang tidak terjangkau."))
    with caplog.at_level(logging.WARNING, logger="cctvai"):
        counts = run_recording(
            make_config(tmp_path / "data"), threading.Event(), sender=sender, duration=0.2, probe_fn=fake_probe
        )
    assert counts == {}
    assert "Perekaman tetap jalan" in caplog.text
    assert len(stage["hub"]) == 1 and stage["hub"][0].stopped == 1
    assert stage["recorders"]["depan"].stopped >= 1


def test_klip_dikirim_berurutan_dan_klip_terakhir_ikut_saat_berhenti(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 2, 0, 1)
    sender = FakeSender()
    counts = run_recording(make_config(data), threading.Event(), sender=sender, duration=0.3, probe_fn=fake_probe)
    assert sender.calls == ["check", f"chat_info {ARCHIVE}", f"chat_info {OWNER}"]
    assert sender.videos == [
        (ARCHIVE, "20261217-080000.mp4"),
        (ARCHIVE, "20261217-080100.mp4"),
        (ARCHIVE, "20261217-080200.mp4"),
    ]
    assert counts == {SENT: 3}
    assert (data / "cctvai.db").is_file()


def test_klip_terakhir_dicatat_begitu_perekam_berhenti(tmp_path):
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    store = Store(data / "cctvai.db")
    finish_last_clip("depan", data, store, fake_probe)(0, 1.0)
    assert [clip.path.name for clip in store.pending_clips()] == ["20261217-080000.mp4", "20261217-080100.mp4"]
    store.close()


def test_perekam_berhenti_klip_terakhirnya_dikirim_tanpa_menunggu(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    stage["die_at_start"] = True
    sender = FakeSender()
    stop = threading.Event()
    options = {"sender": sender, "probe_fn": fake_probe}
    thread = threading.Thread(target=run_recording, args=(make_config(data), stop), kwargs=options)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while len(sender.videos) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        sent_while_running = [name for _, name in sender.videos]
    finally:
        stop.set()
        thread.join(10)
    assert sent_while_running == ["20261217-080000.mp4", "20261217-080100.mp4"]


def test_kamera_putus_dan_pulih_dikabarkan_sekali(tmp_path, stage, monkeypatch):
    monkeypatch.setattr(supervisor, "DOWN_AFTER_SECONDS", 0.4)
    started = time.monotonic()

    def uptime():
        return 0.0 if 0.5 <= time.monotonic() - started < 2.0 else 100.0

    stage["uptime"] = uptime
    sender = FakeSender()
    run_recording(make_config(tmp_path / "data"), threading.Event(), sender=sender, duration=3.0, probe_fn=fake_probe)
    assert [chat for chat, _ in sender.messages] == [OWNER, OWNER]
    assert "Kamera Depan tidak mengirim gambar" in sender.messages[0][1]
    assert "Kamera Depan sudah kembali" in sender.messages[1][1]


def test_ctrl_c_menutup_dengan_rapi_dan_mengirim_klip_terakhir(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    asked = []

    def uptime():
        asked.append(1)
        if len(asked) == 3:
            raise KeyboardInterrupt
        return 100.0

    stage["uptime"] = uptime
    sender = FakeSender()
    started = time.monotonic()
    counts = run_recording(make_config(data), threading.Event(), sender=sender, duration=30, probe_fn=fake_probe)
    assert time.monotonic() - started < 10
    assert counts == {SENT: 2}
    assert [name for _, name in sender.videos] == ["20261217-080000.mp4", "20261217-080100.mp4"]
    assert stage["recorders"]["depan"].stopped >= 1 and stage["hub"][0].stopped == 1


def test_putaran_gagal_tidak_menghentikan_perekaman(tmp_path, stage, caplog):
    data = tmp_path / "data"
    make_clips(data, 0, 1, 2)
    failures = [RuntimeError("gangguan sesaat")]

    def flaky_probe(target, timeout_s=10.0):
        if failures:
            raise failures.pop()
        return CLIP

    sender = FakeSender()
    with caplog.at_level(logging.ERROR, logger="cctvai"):
        counts = run_recording(make_config(data), threading.Event(), sender=sender, duration=0.4, probe_fn=flaky_probe)
    assert counts == {SENT: 3}
    assert "Satu putaran kerja gagal" in caplog.text


def run_in_thread(config, sender, probe_fn=fake_probe, **options):
    stop = threading.Event()
    options.update(sender=sender, probe_fn=probe_fn)
    thread = threading.Thread(target=run_recording, args=(config, stop), kwargs=options)
    thread.start()
    return stop, thread


def test_perekam_dijeda_saat_ruang_disk_di_bawah_batas(tmp_path, stage, monkeypatch, caplog):
    monkeypatch.setattr(supervisor, "DOWN_AFTER_SECONDS", 0.1)
    stage["uptime"] = lambda: 0.0
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    sender = FakeSender()
    with caplog.at_level(logging.ERROR, logger="cctvai"):
        stop, thread = run_in_thread(make_config(data), sender, free_bytes=lambda folder: 1 * GB)
        try:
            assert wait_until(lambda: len(sender.videos) == 2)
            time.sleep(0.4)
            paused = [process.stopped for process in stage["started"]]
        finally:
            stop.set()
            thread.join(10)
    assert paused == [1]
    assert "Perekaman dijeda" in caplog.text
    texts = [text for _, text in sender.messages]
    assert len(texts) == 1 and "hampir penuh" in texts[0] and "perekaman dijeda" in texts[0]
    assert [name for _, name in sender.videos] == ["20261217-080000.mp4", "20261217-080100.mp4"]


def test_perekam_lanjut_setelah_ruang_disk_cukup(tmp_path, stage):
    space = {"free": 1 * GB}
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    sender = FakeSender()
    stop, thread = run_in_thread(make_config(data), sender, free_bytes=lambda folder: space["free"])
    try:
        assert wait_until(lambda: stage["started"] and stage["started"][0].stopped == 1)
        space["free"] = 100 * GB
        assert wait_until(lambda: len(stage["started"]) == 2)
        running = stage["started"][1].stopped
    finally:
        stop.set()
        thread.join(10)
    assert running == 0
    assert any("Perekaman dilanjutkan" in text for _, text in sender.messages)


def test_penjaga_disk_tetap_jalan_walau_pemindaian_klip_gagal(tmp_path, stage):
    data = tmp_path / "data"
    make_clips(data, 0, 1, 2)
    store = Store(data / "cctvai.db")
    old = store.add_clip("depan", clips_dir(data, "depan") / "20261217-080000.mp4", datetime(2026, 12, 17, 8, 0, 0), 60.0, 500)
    store.mark_sent(old.id, datetime(2026, 12, 17, 8, 5, 0))
    store.close()
    broken = {"scan": True}

    def probe_fn(target, timeout_s=10.0):
        if broken["scan"]:
            raise RuntimeError("catatan tidak bisa ditulis")
        return CLIP

    stop, thread = run_in_thread(make_config(data), FakeSender(), probe_fn=probe_fn, free_bytes=lambda folder: 1 * GB)
    try:
        freed = wait_until(lambda: not old.path.exists(), 5.0)
    finally:
        broken["scan"] = False
        stop.set()
        thread.join(10)
    assert freed


def test_klip_ditahan_dilaporkan_belum_terkirim_saat_berhenti(tmp_path, stage, caplog):
    data = tmp_path / "data"
    make_clips(data, 0)
    store = Store(data / "cctvai.db")
    path = clips_dir(data, "depan") / "20261217-080000.mp4"
    store.mark_held(store.add_clip("depan", path, datetime(2026, 12, 17, 8, 0, 0), 60.0, 500).id, "ditolak kemarin")
    store.close()

    class Refusing(FakeSender):
        def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
            raise SendError("other", "Telegram menolak permintaan: tidak dikenal")

    with caplog.at_level(logging.WARNING, logger="cctvai"):
        counts = run_recording(make_config(data), threading.Event(), sender=Refusing(), duration=0.2, probe_fn=fake_probe)
    assert counts == {HELD: 1}
    assert "1 klip belum terkirim" in caplog.text


def test_ringkasan_rekam_menghitung_klip_ditahan_sebagai_menunggu():
    counts = {SENT: 3, NEW: 1, HELD: 2, BROKEN: 1}
    assert rekam.summary(counts) == "Selesai. Catatan klip: terkirim 3, menunggu kirim 3, rusak 1."
    assert rekam.summary({}) == "Selesai. Catatan klip: terkirim 0, menunggu kirim 0, rusak 0."


def test_perintah_rekam_tanpa_kamera_memberi_petunjuk(tmp_path, capsys):
    config = tmp_path / "pengaturan.ini"
    config.write_text(f"[telegram]\ntoken = {fake_token()}\nchat_pemilik = 111\n", encoding="utf-8")
    assert cli.main(["rekam", "--pengaturan", str(config)]) == 2
    assert "cek --ip" in capsys.readouterr().err


def test_masa_simpan_dari_pengaturan_dipakai(tmp_path, stage):
    # Klip direkam dua jam lalu: dengan masa simpan 1 jam berkasnya dihapus begitu terkirim, dengan 3 jam tetap ada.
    started = datetime.now() - timedelta(hours=2)
    left = {}
    for hours in (1, 3):
        data = tmp_path / f"simpan-{hours}" / "data"
        folder = clips_dir(data, "depan")
        folder.mkdir(parents=True)
        (folder / f"{started:{CLIP_TIME_FORMAT}}.mp4").write_bytes(b"x" * 500)
        config = make_config(data, keep_local_hours=hours)
        counts = run_recording(config, threading.Event(), sender=FakeSender(), duration=0.3, probe_fn=fake_probe)
        assert counts == {SENT: 1}
        left[hours] = len(list(folder.glob("*.mp4")))
    assert left == {1: 0, 3: 1}


def test_batas_ruang_disk_dari_pengaturan_dipakai(tmp_path, stage):
    # Sisa 50 GB aman untuk batas bawaan 5 GB, tetapi di bawah batas 100 GB yang diminta pengaturan ini.
    data = tmp_path / "data"
    make_clips(data, 0, 1)
    sender = FakeSender()
    stop, thread = run_in_thread(make_config(data, min_free_gb=100.0), sender, free_bytes=lambda folder: 50 * GB)
    try:
        paused = wait_until(lambda: bool(stage["started"]) and stage["started"][0].stopped == 1, seconds=5.0)
    finally:
        stop.set()
        thread.join(10)
    assert paused
    assert any("hampir penuh" in text for _, text in sender.messages)
