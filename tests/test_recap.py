from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from cctvai import recap
from cctvai.config import AiConfig, RecapConfig
from cctvai.errors import KitError
from cctvai.recap import (
    GAPS_KEY,
    HEARTBEAT_KEY,
    LAST_RECAP_KEY,
    RecapResult,
    RecapService,
    beat,
    next_recap_at,
    recap_since,
    unmonitored,
)
from cctvai.recap_plan import NO_EVENTS
from cctvai.recap_video import RECAP_FOLDER, RecapVideo
from cctvai.sender import SendError, TelegramSender
from cctvai.store import Store
from cctvai.uploader import TELEGRAM_LIMIT_BYTES
from fake_telegram import FakeTelegram
from helpers import fake_token, kit_config

CHAT = 111
NOW = datetime(2026, 12, 19, 22, 0, 0)
API_KEY = "kunci-" + "uji-" + "123"


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), chats=[{"id": CHAT, "type": "private", "first_name": "Budi"}])
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def store(data_dir):
    db = Store(data_dir / "cctvai.db")
    yield db
    db.close()


@pytest.fixture
def config(data_dir):
    return kit_config(data_dir)


def add_event(store, data_dir, label="orang", moment=None, score=0.8, photo=True):
    moment = moment or NOW - timedelta(hours=3)
    path = None
    if photo:
        path = data_dir / "kejadian" / f"{label}-{moment:%H%M%S}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpeg-palsu-" + label.encode("ascii"))
    event = store.add_event("depan", label, moment, score, photo=path)
    store.end_event(event.id, moment + timedelta(seconds=3))
    return event


class VideoFn:
    """video_fn tiruan: mencatat panggilan dan membuat berkas kecil."""

    def __init__(self, result="ok"):
        self.result = result
        self.calls = []

    def __call__(self, store, highlights, camera_names, out_dir, now):
        self.calls.append({"highlights": list(highlights), "names": dict(camera_names), "out_dir": out_dir, "now": now})
        if isinstance(self.result, Exception):
            raise self.result
        if self.result is None:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"rekap-{now:%Y%m%d-%H%M%S}.mp4"
        path.write_bytes(b"video-palsu")
        return RecapVideo(path, 8.0, len(highlights))


class NarrateFn:
    def __init__(self, reply="Hari yang tenang."):
        self.reply = reply
        self.calls = []

    def __call__(self, ai, summary, photos):
        self.calls.append({"ai": ai, "summary": summary, "photos": list(photos)})
        return self.reply


def make_service(config, store, sender, video=None, narrate=None, now=NOW):
    return RecapService(
        config,
        store,
        sender,
        narrate_fn=narrate or NarrateFn(),
        video_fn=video or VideoFn(),
        clock=lambda: now,
    )


def test_tanpa_kejadian_kirim_satu_teks_tanpa_video(config, store, sender, fake):
    video = VideoFn()
    result = make_service(config, store, sender, video=video).run(CHAT, scheduled=False)
    messages = fake.sent("sendMessage")
    assert len(messages) == 1 and NO_EVENTS in messages[0]["fields"]["text"]
    assert fake.sent("sendVideo") == []
    assert video.calls == []
    assert result == RecapResult(since=NOW - timedelta(hours=24), until=NOW, events=0, highlights=0, video=None, narrated=False, video_sent=False
    )


def test_catatan_keadaan_ditulis_sesudah_ringkasan(config, store, sender, fake):
    note = "Deteksi mati: model rusak. Kejadian sejak jalan dinyalakan tidak tercatat, jadi rekap ini belum lengkap."
    service = RecapService(
        config, store, sender, narrate_fn=NarrateFn(), video_fn=VideoFn(), clock=lambda: NOW, note=note
    )
    service.run(CHAT, scheduled=True)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert text.splitlines()[1:] == [NO_EVENTS, note]


# ---------------------------------------------------------------- jam tidak terpantau

GAP_HEADER = "Tidak terpantau (komputer mati atau tidur, atau program tidak berjalan), kejadian pada jam ini tidak tercatat:"


def asleep(store, start, end):
    """Detak jalan terakhir di start, lalu komputer tidur sampai end (detak berikutnya)."""
    store.set_value(HEARTBEAT_KEY, start.isoformat(timespec="seconds"))
    beat(store, end)


def still_beating(store, moment=NOW - timedelta(minutes=1)):
    store.set_value(HEARTBEAT_KEY, moment.isoformat(timespec="seconds"))


def test_detak_pertama_dan_detak_rutin_tidak_mencatat_celah(store):
    beat(store, NOW)
    beat(store, NOW + timedelta(minutes=10))  # tepat 10 menit masih detak rutin
    assert store.get_value(HEARTBEAT_KEY) == "2026-12-19T22:10:00"
    assert unmonitored(store, NOW - timedelta(hours=1), NOW + timedelta(minutes=10)) == []


def test_detak_terputus_lebih_dari_sepuluh_menit_menjadi_celah(store):
    start, end = datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 1, 10, 1)
    asleep(store, start, end)
    assert unmonitored(store, NOW - timedelta(hours=24), end) == [(start, end)]


def test_celah_yang_bersambung_digabung(store):
    asleep(store, datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 3, 0))
    # Jalan menyala 03:00 lalu langsung berhenti, dan baru menyala lagi 05:00.
    beat(store, datetime(2026, 12, 19, 5, 0))
    found = unmonitored(store, NOW - timedelta(hours=24), datetime(2026, 12, 19, 5, 0))
    assert found == [(datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 5, 0))]


def test_rekap_menyebut_celah_dan_celah_yang_masih_terbuka(config, store, sender, fake):
    asleep(store, datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 6, 30))
    # Detak terakhir 20:00: sejak itu jalan tidak berjalan, misalnya rekap lewat perintah rekap --sekarang.
    still_beating(store, datetime(2026, 12, 19, 20, 0))
    make_service(config, store, sender).run(CHAT, scheduled=True)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert text.splitlines()[1:] == [
        NO_EVENTS,
        GAP_HEADER,
        "- 19 Des 01:00 sampai 19 Des 06:30",
        "- 19 Des 20:00 sampai 19 Des 22:00",
    ]


def test_celah_di_luar_rentang_atau_kurang_dari_sepuluh_menit_di_dalamnya_tidak_disebut(config, store, sender, fake):
    store.set_value(LAST_RECAP_KEY, "2026-12-19T08:00:00")
    asleep(store, datetime(2026, 12, 19, 2, 0), datetime(2026, 12, 19, 8, 5))  # hanya 5 menit di dalam rentang
    still_beating(store)
    make_service(config, store, sender).run(CHAT, scheduled=True)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert text.splitlines()[1:] == [NO_EVENTS]


def test_paling_banyak_lima_celah_disebut(config, store, sender, fake):
    for hour in range(1, 8):
        asleep(store, datetime(2026, 12, 19, hour, 0), datetime(2026, 12, 19, hour, 30))
    still_beating(store)
    make_service(config, store, sender).run(CHAT, scheduled=True)
    lines = fake.sent("sendMessage")[0]["fields"]["text"].splitlines()
    assert lines[2:] == [
        GAP_HEADER,
        "- 19 Des 01:00 sampai 19 Des 01:30",
        "- 19 Des 02:00 sampai 19 Des 02:30",
        "- 19 Des 03:00 sampai 19 Des 03:30",
        "- 19 Des 04:00 sampai 19 Des 04:30",
        "- 19 Des 05:00 sampai 19 Des 05:30",
        "- dan 2 rentang lain",
    ]


def test_catatan_celah_rusak_diabaikan_dan_rekap_tetap_terkirim(config, store, sender, fake, caplog):
    store.set_value(GAPS_KEY, "bukan-json")
    still_beating(store)
    make_service(config, store, sender).run(CHAT, scheduled=True)
    assert fake.sent("sendMessage")[0]["fields"]["text"].splitlines()[1:] == [NO_EVENTS]
    assert "Catatan jam tidak terpantau rusak" in caplog.text
    # Celah baru menimpa catatan yang rusak.
    asleep(store, datetime(2026, 12, 19, 22, 30), datetime(2026, 12, 19, 23, 0))
    assert unmonitored(store, NOW, datetime(2026, 12, 19, 23, 0)) == [
        (datetime(2026, 12, 19, 22, 30), datetime(2026, 12, 19, 23, 0))
    ]


def test_dengan_kejadian_kirim_teks_lalu_video(config, store, data_dir, sender, fake):
    add_event(store, data_dir, "orang")
    add_event(store, data_dir, "mobil", moment=NOW - timedelta(hours=5))
    video = VideoFn()
    result = make_service(config, store, sender, video=video).run(CHAT, scheduled=False)
    order = [call["method"] for call in fake.calls if call["method"] in ("sendMessage", "sendVideo")]
    assert order == ["sendMessage", "sendVideo"]
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert "Rekap CCTV" in text and "orang 1" in text and "mobil 1" in text
    sent = fake.sent("sendVideo")[0]["fields"]
    assert sent["caption"] == "Video rekap: 2 sorotan, 8 detik"
    assert sent["width"] == "1280" and sent["height"] == "720" and sent["duration"] == "8"
    assert result.events == 2 and result.highlights == 2 and result.video is not None and result.video.is_file()
    assert result.video_sent is True
    assert video.calls[0]["names"] == {"depan": "Kamera Depan"}
    assert video.calls[0]["out_dir"] == data_dir / RECAP_FOLDER
    assert video.calls[0]["now"] == NOW


def test_terjadwal_memajukan_kunci_dan_manual_tidak(config, store, data_dir, sender):
    add_event(store, data_dir)
    service = make_service(config, store, sender)
    service.run(CHAT, scheduled=False)
    assert store.get_value(LAST_RECAP_KEY) is None
    service.run(CHAT, scheduled=True)
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"
    assert recap_since(store, NOW + timedelta(hours=1)) == NOW


def test_rentang_mengikuti_rekap_terakhir(config, store, data_dir, sender, fake):
    store.set_value(LAST_RECAP_KEY, "2026-12-19T01:00:00")
    add_event(store, data_dir, "orang", moment=datetime(2026, 12, 19, 0, 30, 0))
    add_event(store, data_dir, "mobil", moment=datetime(2026, 12, 19, 9, 0, 0))
    result = make_service(config, store, sender).run(CHAT, scheduled=False)
    assert result.since == datetime(2026, 12, 19, 1, 0, 0) and result.events == 1
    assert "mobil 1" in fake.sent("sendMessage")[0]["fields"]["text"]


def test_rentang_pertama_24_jam(store):
    assert recap_since(store, NOW) == NOW - timedelta(hours=24)


def test_nilai_rusak_dianggap_belum_pernah_dengan_satu_peringatan(store, caplog):
    store.set_value(LAST_RECAP_KEY, "bukan-waktu")
    with caplog.at_level("WARNING"):
        assert recap_since(store, NOW) == NOW - timedelta(hours=24)
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1 and warnings[0].getMessage().isascii()


class BrokenSender:
    """fail_on: "message" (teks pertama gagal), "video", atau "video-dan-kabar" (video dan pesan sesudah teks pertama gagal)."""

    def __init__(self, fail_on):
        self.fail_on = fail_on
        self.calls = []
        self.texts = []

    def send_message(self, chat_id, text):
        self.calls.append("message")
        self.texts.append(text)
        if self.fail_on == "message" or (self.fail_on == "video-dan-kabar" and len(self.texts) > 1):
            raise SendError("network", "Internet atau Telegram sedang tidak terjangkau.")

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.calls.append("video")
        if self.fail_on in ("video", "video-dan-kabar"):
            raise SendError("network", "Internet atau Telegram sedang tidak terjangkau.")


def test_gagal_kirim_teks_tidak_memajukan_kunci(config, store, data_dir):
    add_event(store, data_dir)
    service = make_service(config, store, BrokenSender("message"))
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    assert store.get_value(LAST_RECAP_KEY) is None


def test_gagal_kirim_teks_rekap_manual_tidak_meninggalkan_video_percobaan_itu(config, store, data_dir):
    # Rekap manual tidak dicoba ulang, jadi videonya tidak disimpan untuk percobaan berikutnya.
    add_event(store, data_dir)
    service = make_service(config, store, BrokenSender("message"))
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=False)
    assert list((data_dir / RECAP_FOLDER).glob("rekap-*.mp4")) == []


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FlakySender:
    """Teks gagal terkirim pada fail_messages percobaan pertama (Telegram tidak terjangkau), sesudahnya berhasil."""

    def __init__(self, fail_messages=1):
        self.fail_messages = fail_messages
        self.attempts = []
        self.videos = []

    def send_message(self, chat_id, text):
        self.attempts.append(text)
        if self.fail_messages > 0:
            self.fail_messages -= 1
            raise SendError("network", "Internet atau Telegram sedang tidak terjangkau.")

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.videos.append(path)


def retry_service(config, store, sender, clock, video, narrate):
    return RecapService(config, store, sender, narrate_fn=narrate, video_fn=video, clock=clock)


def test_percobaan_ulang_rekap_terjadwal_memakai_video_dan_narasi_percobaan_pertama(config, store, data_dir):
    config = replace(config, ai=AiConfig(url="http://127.0.0.1:9", model="model-uji"))
    add_event(store, data_dir, "orang")
    clock, video, narrate, flaky = Clock(NOW), VideoFn(), NarrateFn("Hari yang tenang."), FlakySender()
    service = retry_service(config, store, flaky, clock, video, narrate)
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    clock.now = NOW + timedelta(minutes=10)
    add_event(store, data_dir, "mobil", moment=NOW + timedelta(minutes=5))
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == 1 and len(narrate.calls) == 1
    assert flaky.attempts[1] == flaky.attempts[0] and flaky.attempts[0].endswith("\n\nNarasi AI: Hari yang tenang.")
    assert flaky.videos == [data_dir / RECAP_FOLDER / "rekap-20261219-220000.mp4"]
    assert result.until == NOW and result.events == 1 and result.narrated is True and result.video_sent is True
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"


def test_kegagalan_berturut_turut_tetap_memakai_susunan_percobaan_pertama(config, store, data_dir):
    # Internet putus berjam-jam: tiap percobaan ulang yang gagal lagi tetap menyimpan susunan yang sama.
    config = replace(config, ai=AiConfig(url="http://127.0.0.1:9", model="model-uji"))
    add_event(store, data_dir, "orang")
    clock, video, narrate = Clock(NOW), VideoFn(), NarrateFn("Hari yang tenang.")
    flaky = FlakySender(fail_messages=2)
    service = retry_service(config, store, flaky, clock, video, narrate)
    for minutes in (0, 10):
        clock.now = NOW + timedelta(minutes=minutes)
        with pytest.raises(SendError):
            service.run(CHAT, scheduled=True)
    clock.now = NOW + timedelta(minutes=20)
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == 1 and len(narrate.calls) == 1
    assert len(flaky.attempts) == 3 and len(set(flaky.attempts)) == 1
    assert flaky.videos == [data_dir / RECAP_FOLDER / "rekap-20261219-220000.mp4"]
    assert result.until == NOW


def test_sesudah_percobaan_ulang_berhasil_rekap_berikutnya_disusun_baru_dan_memuat_kejadian_sesudahnya(
    config, store, data_dir
):
    add_event(store, data_dir, "orang")
    clock, video, flaky = Clock(NOW), VideoFn(), FlakySender()
    service = retry_service(config, store, flaky, clock, video, NarrateFn())
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    clock.now = NOW + timedelta(minutes=10)
    add_event(store, data_dir, "mobil", moment=NOW + timedelta(minutes=5))
    service.run(CHAT, scheduled=True)
    clock.now = NOW + timedelta(days=1)
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == 2
    assert result.since == NOW and result.events == 1 and "mobil 1" in flaky.attempts[-1]


def test_narasi_yang_gagal_diminta_lagi_pada_percobaan_ulang(config, store, data_dir):
    # Internet putus biasanya membuat narasi dan pengiriman teks gagal bersamaan.
    config = replace(config, ai=AiConfig(url="http://127.0.0.1:9", model="model-uji"))
    add_event(store, data_dir, "orang")
    clock, video, narrate, flaky = Clock(NOW), VideoFn(), NarrateFn(None), FlakySender()
    service = retry_service(config, store, flaky, clock, video, narrate)
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    narrate.reply = "Ada satu orang sore tadi."
    clock.now = NOW + timedelta(minutes=10)
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == 1 and len(narrate.calls) == 2
    assert narrate.calls[1]["summary"] == narrate.calls[0]["summary"]
    assert narrate.calls[1]["photos"] == narrate.calls[0]["photos"] == [b"jpeg-palsu-orang"]
    assert flaky.attempts[1].endswith("\n\nNarasi AI: Ada satu orang sore tadi.") and result.narrated is True


@pytest.mark.parametrize(
    "later, reused",
    [(timedelta(hours=23, minutes=59, seconds=59), True), (timedelta(days=1), False)],
)
def test_susunan_rekap_dipakai_ulang_sampai_jadwal_rekap_berikutnya_lalu_dibuang(
    config, store, data_dir, later, reused
):
    # Percobaan ulang yang terlambat (komputer tidur) tetap memakai susunannya; begitu jadwal rekap berikutnya tiba,
    # rekap disusun baru sejak rekap terakhir yang terkirim.
    store.set_value(LAST_RECAP_KEY, "2026-12-18T22:00:00")
    add_event(store, data_dir, "orang")
    clock, video, flaky = Clock(NOW), VideoFn(), FlakySender()
    service = retry_service(config, store, flaky, clock, video, NarrateFn())
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    first = data_dir / RECAP_FOLDER / "rekap-20261219-220000.mp4"
    clock.now = NOW + later
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == (1 if reused else 2)
    assert result.until == (NOW if reused else NOW + later)
    assert first.exists() is reused


def test_rekap_jadwal_berikutnya_disusun_baru_walau_percobaan_ulang_sesudah_bangun_gagal_lagi(
    config, store, data_dir
):
    # Gagal pukul 22:00, komputer tidur lalu bangun pukul 11:00 dan percobaan ulang gagal lagi (internet belum
    # tersambung). Rekap 22:00 berikutnya memuat semua kejadian sampai 22:00 itu, bukan susunan lama.
    store.set_value(LAST_RECAP_KEY, "2026-12-18T22:00:00")
    add_event(store, data_dir, "orang")
    clock, video, flaky = Clock(NOW), VideoFn(), FlakySender(fail_messages=2)
    service = retry_service(config, store, flaky, clock, video, NarrateFn())
    for later in (timedelta(0), timedelta(hours=13)):
        clock.now = NOW + later
        with pytest.raises(SendError):
            service.run(CHAT, scheduled=True)
    add_event(store, data_dir, "mobil", moment=NOW + timedelta(hours=18))
    clock.now = NOW + timedelta(days=1)
    result = service.run(CHAT, scheduled=True)
    assert len(video.calls) == 2
    assert result.since == NOW - timedelta(days=1) and result.until == NOW + timedelta(days=1) and result.events == 2
    assert "mobil 1" in flaky.attempts[-1] and "orang 1" in flaky.attempts[-1]
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-20T22:00:00"


def test_galat_video_percobaan_pertama_ikut_dipakai_ulang(config, store, data_dir):
    # Video disusun di komputer sendiri, jadi galatnya tidak ikut pulih saat internet kembali.
    add_event(store, data_dir)
    clock, video, flaky = Clock(NOW), VideoFn(KitError("Pasang FFmpeg dari gyan.dev.")), FlakySender()
    service = retry_service(config, store, flaky, clock, video, NarrateFn())
    with pytest.raises(SendError):
        service.run(CHAT, scheduled=True)
    clock.now = NOW + timedelta(minutes=10)
    service.run(CHAT, scheduled=True)
    assert len(video.calls) == 1 and flaky.videos == []
    assert "Video rekap tidak bisa dibuat: Pasang FFmpeg dari gyan.dev." in flaky.attempts[1]


def test_rekap_memuat_semua_kejadian_walau_lebih_dari_lima_ribu(config, store, data_dir, sender, fake):
    start = NOW - timedelta(hours=14)
    stamps = [(start + timedelta(seconds=5 * number)).isoformat(timespec="seconds") for number in range(5001)]
    with closing(sqlite3.connect(data_dir / "cctvai.db")) as db, db:
        db.executemany(
            "INSERT INTO events (camera, label, started_at, last_seen_at, score) VALUES ('depan', 'mobil', ?, ?, 0.8)",
            [(stamp, stamp) for stamp in stamps],
        )
    add_event(store, data_dir, "orang", moment=NOW - timedelta(minutes=5))
    result = make_service(config, store, sender).run(CHAT, scheduled=False)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert result.events == 5002
    assert "mobil 5001" in text and "orang 1" in text


def test_gagal_kirim_video_sesudah_teks_dikabarkan_sekali_dan_kunci_maju(config, store, data_dir, caplog):
    # Teks sudah sampai: rekap tidak diulang (teks tidak terkirim berkali-kali), pemilik dikabari satu pesan.
    add_event(store, data_dir)
    broken = BrokenSender("video")
    result = make_service(config, store, broken).run(CHAT, scheduled=True)
    assert broken.calls == ["message", "video", "message"]
    note = broken.texts[1]
    assert note.startswith("Video rekap gagal dikirim: Internet atau Telegram sedang tidak terjangkau.")
    assert "rekap-20261219-220000.mp4" in note and f"folder {RECAP_FOLDER}" in note
    assert result.video_sent is False and result.video is not None and result.video.is_file()
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"
    assert any("Video rekap gagal dikirim" in record.getMessage() for record in caplog.records)


def test_kabar_video_gagal_yang_ikut_gagal_tidak_membatalkan_rekap(config, store, data_dir):
    add_event(store, data_dir)
    broken = BrokenSender("video-dan-kabar")
    result = make_service(config, store, broken).run(CHAT, scheduled=True)
    assert broken.calls == ["message", "video", "message"]
    assert result.video_sent is False
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"


def test_video_terlalu_besar_tidak_dikirim_dan_disebut_di_teks(config, store, data_dir, sender, fake, monkeypatch):
    monkeypatch.setattr(recap, "TELEGRAM_LIMIT_BYTES", 5)
    add_event(store, data_dir)
    result = make_service(config, store, sender).run(CHAT, scheduled=True)
    assert fake.sent("sendVideo") == []
    messages = fake.sent("sendMessage")
    assert len(messages) == 1
    text = messages[0]["fields"]["text"]
    assert "Video rekap terlalu besar untuk dikirim lewat Telegram" in text
    assert "rekap-20261219-220000.mp4" in text and f"folder {RECAP_FOLDER}" in text
    assert result.video_sent is False and result.video is not None and result.video.is_file()
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"


def test_narasi_dipakai_bila_hidup_dan_foto_dikirim_ke_narator(config, store, data_dir, sender, fake):
    ai = AiConfig(url="http://127.0.0.1:9", model="model-uji", api_key=API_KEY)
    config = replace(config, ai=ai)
    add_event(store, data_dir, "orang", score=0.9)
    narrate = NarrateFn("Hari yang tenang di toko.")
    result = make_service(config, store, sender, narrate=narrate).run(CHAT, scheduled=False)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert text.endswith("\n\nNarasi AI: Hari yang tenang di toko.")
    assert result.narrated is True
    call = narrate.calls[0]
    assert call["ai"] == ai and call["photos"] == [b"jpeg-palsu-orang"]
    assert call["summary"] in text and "Narasi AI" not in call["summary"]


def test_narasi_tidak_dipanggil_bila_ai_mati(config, store, data_dir, sender):
    add_event(store, data_dir)
    narrate = NarrateFn()
    result = make_service(config, store, sender, narrate=narrate).run(CHAT, scheduled=False)
    assert narrate.calls == [] and result.narrated is False


def test_narasi_none_tidak_mengubah_teks(config, store, data_dir, sender, fake):
    config = replace(config, ai=AiConfig(url="http://127.0.0.1:9", model="model-uji"))
    add_event(store, data_dir)
    narrate = NarrateFn(None)
    result = make_service(config, store, sender, narrate=narrate).run(CHAT, scheduled=False)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert "Narasi AI" not in text and text == narrate.calls[0]["summary"]
    assert result.narrated is False


def test_foto_narasi_dipilih_dari_skor_tertinggi_paling_banyak_empat_dan_yang_rusak_dilewati(
    config, store, data_dir, sender
):
    config = replace(config, ai=AiConfig(url="http://127.0.0.1:9", model="model-uji"))
    for number in range(7):
        add_event(store, data_dir, "orang", moment=NOW - timedelta(hours=10 - number), score=0.5 + number / 20)
    # Kejadian berskor tertinggi (nomor 6) berkas fotonya dihapus: dilewati, bukan menggagalkan rekap.
    (data_dir / "kejadian" / f"orang-{NOW - timedelta(hours=4):%H%M%S}.jpg").unlink()
    narrate = NarrateFn()
    make_service(config, store, sender, narrate=narrate).run(CHAT, scheduled=False)
    assert len(narrate.calls[0]["photos"]) == 4


def test_galat_video_tetap_mengirim_teks_dengan_baris_sebab(config, store, data_dir, sender, fake, caplog):
    add_event(store, data_dir)
    video = VideoFn(KitError("Pasang FFmpeg dari gyan.dev."))
    with caplog.at_level("WARNING"):
        result = make_service(config, store, sender, video=video).run(CHAT, scheduled=True)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert "Video rekap tidak bisa dibuat: Pasang FFmpeg dari gyan.dev." in text
    assert fake.sent("sendVideo") == [] and result.video is None
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"
    assert any("Video rekap" in record.getMessage() for record in caplog.records)


def test_galat_disk_saat_video_tetap_mengirim_teks_dan_memajukan_kunci(config, store, data_dir, sender, fake):
    add_event(store, data_dir)
    video = VideoFn(OSError("disk penuh"))
    result = make_service(config, store, sender, video=video).run(CHAT, scheduled=True)
    text = fake.sent("sendMessage")[0]["fields"]["text"]
    assert "Video rekap tidak bisa dibuat" in text
    assert fake.sent("sendVideo") == [] and result.video is None
    assert store.get_value(LAST_RECAP_KEY) == "2026-12-19T22:00:00"


def test_tanpa_potongan_tidak_ada_video_dan_tidak_ada_baris_sebab(config, store, data_dir, sender, fake):
    add_event(store, data_dir)
    result = make_service(config, store, sender, video=VideoFn(None)).run(CHAT, scheduled=False)
    assert "Video rekap tidak bisa" not in fake.sent("sendMessage")[0]["fields"]["text"]
    assert fake.sent("sendVideo") == [] and result.video is None and result.highlights == 1


def test_rekap_lama_dibersihkan_juga_tanpa_video(config, store, data_dir, sender):
    folder = data_dir / RECAP_FOLDER
    folder.mkdir(parents=True)
    old = folder / "rekap-20261201-220000.mp4"
    old.write_bytes(b"lama")
    stamp = (NOW - timedelta(days=10)).timestamp()
    os.utime(old, (stamp, stamp))
    make_service(config, store, sender).run(CHAT, scheduled=False)
    assert not old.exists()


def test_dua_rekap_bersamaan_berjalan_bergiliran(config, store, data_dir, sender):
    add_event(store, data_dir)
    spans = []

    def slow_video(store_, highlights, names, out_dir, now):
        start = time.monotonic()
        time.sleep(0.3)
        spans.append((start, time.monotonic()))
        return None

    service = make_service(config, store, sender, video=slow_video)
    errors = []

    def work():
        try:
            service.run(CHAT, scheduled=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == [] and len(spans) == 2
    first, second = sorted(spans)
    assert first[1] <= second[0]


def test_jadwal_berikutnya_sebelum_dan_sesudah_jam_rekap():
    at = 22 * 60
    assert next_recap_at(datetime(2026, 12, 19, 9, 30, 15), at) == datetime(2026, 12, 19, 22, 0, 0)
    assert next_recap_at(datetime(2026, 12, 19, 22, 0, 1), at) == datetime(2026, 12, 20, 22, 0, 0)
    assert next_recap_at(datetime(2026, 12, 19, 23, 59, 59), at) == datetime(2026, 12, 20, 22, 0, 0)


def test_jadwal_tepat_di_jam_rekap_menunjuk_hari_berikutnya():
    assert next_recap_at(datetime(2026, 12, 19, 22, 0, 0), 22 * 60) == datetime(2026, 12, 20, 22, 0, 0)
    assert next_recap_at(datetime(2026, 12, 19, 21, 30, 0), 21 * 60 + 30) == datetime(2026, 12, 20, 21, 30, 0)


def test_konstanta_dan_pengaturan_rekap_bawaan():
    assert recap.FIRST_RECAP_HOURS == 24 and recap.RETRY_MINUTES == 10 and recap.RETRY_LIMIT_HOURS == 12
    assert recap.TELEGRAM_LIMIT_BYTES == TELEGRAM_LIMIT_BYTES
    assert RecapConfig().at_minutes == 22 * 60
