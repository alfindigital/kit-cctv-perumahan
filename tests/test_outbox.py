"""Tes antrean kabar dan alarm: tahan internet putus, urutan terjaga, utas berhenti rapi."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

import pytest

import cctvai.outbox as outbox_module
from cctvai.outbox import ALARM, KABAR, LATE_SECONDS, Outbox
from cctvai.sender import SendError, TelegramSender
from cctvai.store import Store
from fake_telegram import FakeTelegram
from helpers import fake_token

OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
GROUP = {"id": -100555, "type": "group", "title": "Keluarga"}


class Clock:
    """Jam tiruan: bisa dimajukan dari tes."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 18, 10, 0, 0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def wait_until(condition, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), [OWNER, GROUP])
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "catatan.db")
    yield db
    db.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def box(store, sender, clock):
    return Outbox(store, sender, clock=clock)


def texts(fake) -> list[str]:
    return [call["fields"]["text"] for call in fake.sent("sendMessage")]


def test_kabar_terkirim_berurutan(box, fake, store):
    for number in range(3):
        assert box.put_text(111, f"kabar {number}") is True
    assert store.outbox_size() == 3
    assert box.flush_once() == 3
    assert texts(fake) == ["kabar 0", "kabar 1", "kabar 2"]
    assert store.outbox_size() == 0


def test_tujuan_kosong_tidak_masuk_antrean(box, store, caplog):
    with caplog.at_level(logging.WARNING, logger="cctvai.outbox"):
        assert box.put_text(None, "halo") is False
        assert box.put_photo(None, None, "halo") is False
    assert store.outbox_size() == 0
    assert caplog.records


def test_internet_putus_kabar_tidak_hilang_lalu_terkirim_saat_pulih(box, fake, store, clock):
    fake.fail_next(502, "Bad Gateway", method="sendMessage", times=1)
    box.put_text(111, "satu")
    box.put_text(111, "dua")
    assert box.flush_once() == 0
    assert store.outbox_size() == 2
    # Belum waktunya coba lagi: tidak ada panggilan baru.
    assert box.flush_once() == 0
    assert texts(fake) == []
    clock.advance(11)
    assert box.flush_once() == 2
    assert texts(fake) == ["satu", "dua"]
    assert store.outbox_size() == 0


def test_server_tertutup_kabar_tetap_tersimpan(store, clock, fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    fake.close()
    box = Outbox(store, client, clock=clock)
    try:
        box.put_text(111, "tetap ada")
        assert box.flush_once() == 0
        assert store.outbox_size() == 1
    finally:
        client.close()


def test_kabar_terlambat_diberi_awalan(box, fake, clock):
    box.put_text(111, "tepat waktu")
    clock.advance(LATE_SECONDS - 10)
    box.flush_once()
    box.put_text(111, "terlambat")
    clock.advance(LATE_SECONDS + 60)
    box.flush_once()
    assert texts(fake) == ["tepat waktu", "Kabar tertunda dari 10:04. terlambat"]


def test_kabar_lebih_dari_24_jam_dibuang_dengan_catatan(box, fake, store, clock, caplog):
    box.put_text(111, "basi")
    clock.advance(25 * 3600)
    with caplog.at_level(logging.WARNING, logger="cctvai.outbox"):
        assert box.flush_once() == 0
    assert store.outbox_size() == 0
    assert texts(fake) == []
    assert any("24" in record.getMessage() for record in caplog.records)


def test_foto_alarm_terkirim_sebagai_foto(box, fake, tmp_path):
    photo = tmp_path / "kejadian.jpg"
    photo.write_bytes(b"\xff\xd8" + b"x" * 300)
    assert box.put_photo(111, photo, "Ada orang") is True
    assert box.flush_once() == 1
    call = fake.sent("sendPhoto")[0]
    assert call["fields"]["caption"] == "Ada orang"
    assert call["files"]["photo"]["size"] == 302
    assert fake.sent("sendMessage") == []


def test_foto_hilang_dikirim_sebagai_teks(box, fake, store, tmp_path):
    box.put_photo(111, tmp_path / "tidak-ada.jpg", "Ada orang di gerbang")
    box.put_photo(111, None, "Tanpa foto")
    assert box.flush_once() == 2
    assert texts(fake) == ["Ada orang di gerbang", "Tanpa foto"]
    assert fake.sent("sendPhoto") == []
    assert store.outbox_size() == 0


def test_alarm_dan_kabar_memakai_jenis_masing_masing(box, store):
    box.put_text(111, "kabar")
    box.put_photo(111, None, "alarm")
    kinds = [item.kind for item in store.due_outbox(datetime(2027, 1, 1))]
    assert kinds == [KABAR, ALARM]


def test_chat_salah_tidak_menghentikan_item_lain(box, fake, store, clock, caplog):
    box.put_text(999, "ke chat tak dikenal")
    box.put_text(111, "ke pemilik")
    with caplog.at_level(logging.WARNING, logger="cctvai.outbox"):
        assert box.flush_once() == 1
    delivered = [c["fields"]["text"] for c in fake.sent("sendMessage") if c["fields"]["chat_id"] == "111"]
    assert delivered == ["ke pemilik"]
    left = store.due_outbox(clock.now + timedelta(days=1))
    assert [item.chat for item in left] == [999]
    assert left[0].attempts == 1
    # Belum jatuh tempo lagi sampai 300 detik berlalu.
    assert store.due_outbox(clock.now + timedelta(seconds=299)) == []
    assert len(store.due_outbox(clock.now + timedelta(seconds=300))) == 1


def test_peringatan_chat_salah_dicatat_sekali(box, clock, caplog):
    box.put_text(999, "satu")
    box.put_text(998, "dua")
    with caplog.at_level(logging.WARNING, logger="cctvai.outbox"):
        box.flush_once()
        clock.advance(301)
        box.flush_once()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_alarm_ke_chat_lain_yang_ditolak_dikabarkan_sekali_ke_pemilik(store, sender, fake, clock):
    # Grup alarm dinaikkan jadi supergrup atau bot dikeluarkan sesudah jalan menyala: pemilik harus tahu.
    box = Outbox(store, sender, clock=clock, owner_chat=111)
    box.put_text(999, "Alarm: orang terdeteksi.", ALARM)
    box.put_text(999, "Alarm: orang terdeteksi lagi.", ALARM)
    box.flush_once()
    box.flush_once()
    clock.advance(301)
    box.flush_once()
    box.flush_once()
    to_owner = [c["fields"]["text"] for c in fake.sent("sendMessage") if c["fields"]["chat_id"] == "111"]
    assert len(to_owner) == 1
    assert to_owner[0].startswith("Alarm ke chat 999 tidak terkirim.")
    assert "chat_alarm" in to_owner[0]
    assert [item.chat for item in store.due_outbox(clock.now + timedelta(days=1))] == [999, 999]


def test_kabar_ke_pemilik_yang_ditolak_tidak_dikabarkan_ke_dirinya(store, sender, fake, clock):
    box = Outbox(store, sender, clock=clock, owner_chat=999)
    box.put_text(999, "Alarm: orang terdeteksi.", ALARM)
    box.flush_once()
    box.flush_once()
    # Hanya percobaan kirim alarm itu sendiri; tidak ada kabar tambahan ke chat yang sama-sama ditolak.
    assert texts(fake) == ["Alarm: orang terdeteksi."]
    assert store.outbox_size() == 1


def test_flood_menunggu_sesuai_retry_after_dan_menahan_urutan(box, fake, store, clock):
    fake.fail_next(429, "Too Many Requests: retry after 7", method="sendMessage", retry_after=7)
    box.put_text(111, "pertama")
    box.put_text(111, "kedua")
    assert box.flush_once() == 0
    assert fake.sent("sendMessage") == []
    items = store.due_outbox(clock.now + timedelta(days=1))
    assert [item.attempts for item in items] == [0, 0]
    clock.advance(6)
    assert box.flush_once() == 0
    clock.advance(2)
    assert box.flush_once() == 2
    assert texts(fake) == ["pertama", "kedua"]


def test_kabar_baru_tidak_mendahului_kabar_lama_yang_tertunda(box, fake, store, clock):
    fake.fail_next(502, "Bad Gateway", method="sendMessage", times=1)
    box.put_text(111, "A lama")
    assert box.flush_once() == 0
    clock.advance(5)
    box.put_text(111, "B baru")
    assert box.flush_once() == 0
    assert texts(fake) == []
    clock.advance(6)
    for _ in range(3):
        box.flush_once()
    assert texts(fake) == ["A lama", "B baru"]


def test_galat_lain_dibuang_setelah_lima_kali(box, fake, store, clock):
    fake.fail_next(400, "Bad Request: pesan aneh", method="sendMessage", times=5)
    box.put_text(111, "ditolak terus")
    for round_number in range(5):
        assert store.outbox_size() == 1
        assert box.flush_once() == 0
        clock.advance(301)
    assert store.outbox_size() == 0
    assert texts(fake) == []


def test_notify_mengantre_ke_pemilik(store, sender, fake, clock):
    box = Outbox(store, sender, clock=clock)
    assert box.notify("halo") is False
    box.owner_chat = 111
    assert box.notify("halo pemilik") is True
    box.flush_once()
    assert texts(fake) == ["halo pemilik"]
    assert store.outbox_size() == 0


def test_owner_chat_dari_argumen_konstruktor(store, sender, fake, clock):
    box = Outbox(store, sender, clock=clock, owner_chat=111)
    assert box.owner_chat == 111
    assert box.notify("lewat argumen") is True
    assert store.due_outbox(clock.now)[0].kind == KABAR


def test_utas_mengirim_tanpa_menunggu_dua_detik_dan_berhenti_rapi(box, fake):
    box.start()
    try:
        names = [thread.name for thread in threading.enumerate()]
        assert "antrean" in names
        time.sleep(0.3)
        started = time.monotonic()
        box.put_text(111, "cepat")
        assert wait_until(lambda: texts(fake) == ["cepat"])
        assert time.monotonic() - started < 1.5
    finally:
        box.stop()
    assert "antrean" not in [thread.name for thread in threading.enumerate()]


def test_start_dua_kali_dan_stop_tanpa_start_aman(box):
    box.stop()
    box.start()
    box.start()
    assert [thread.name for thread in threading.enumerate()].count("antrean") == 1
    box.stop()
    box.stop()


class Flaky:
    """Pengirim tiruan: gagal dengan galat tak terduga beberapa kali, lalu normal."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.sent: list[str] = []

    def send_message(self, chat_id: int, text: str) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("rusak mendadak")
        self.sent.append(text)

    def send_photo(self, chat_id, photo, caption="", filename="foto.jpg") -> None:
        raise SendError("other", "tidak dipakai")


def test_galat_tak_terduga_dicatat_sekali_dan_utas_tetap_hidup(store, clock, monkeypatch, caplog):
    monkeypatch.setattr(outbox_module, "LOOP_SECONDS", 0.05)
    flaky = Flaky(failures=3)
    box = Outbox(store, flaky, clock=clock)
    box.put_text(111, "tetap terkirim")
    with caplog.at_level(logging.WARNING, logger="cctvai.outbox"):
        box.start()

        def sent_after_retry_pause() -> bool:
            # Galat tak terduga dihitung seperti penolakan biasa, jadi kabar dicoba lagi sesudah jedanya.
            clock.advance(300)
            return len(flaky.sent) == 1 and flaky.sent[0].endswith("tetap terkirim")

        try:
            assert wait_until(sent_after_retry_pause)
        finally:
            box.stop()
    errors = [r for r in caplog.records if "RuntimeError" in r.getMessage()]
    assert len(errors) == 1
    assert store.outbox_size() == 0


class _BrokenSender:
    """Pengirim yang melempar galat di luar SendError untuk kabar tertentu."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_message(self, chat_id: int, text: str) -> None:
        if "rusak" in text:
            raise RuntimeError("galat tak terduga")
        self.sent.append(text)

    def send_photo(self, chat_id: int, photo: bytes, caption: str = "", filename: str = "foto.jpg") -> None:
        self.send_message(chat_id, caption)


def test_galat_tak_terduga_dari_pengirim_tidak_menahan_kabar_lain(store, clock):
    broken = _BrokenSender()
    box = Outbox(store, broken, clock=clock)
    box.put_text(111, "kabar rusak")
    box.put_text(111, "kabar baik")
    assert box.flush_once() == 1
    assert broken.sent == ["kabar baik"]
    [held] = store.due_outbox(clock() + timedelta(hours=1))
    assert held.text == "kabar rusak"
    assert held.attempts == 1
