"""Tes bot perintah Telegram khusus pemilik: hanya pemilik dilayani, galat penangan tidak mematikan bot."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from cctvai.bot import (
    COMMANDS,
    CONFLICT_PAUSE,
    HELP_TEXT,
    IGNORE_LOG_SECONDS,
    POLL_SECONDS,
    BotCommands,
    parse_command,
)
from cctvai.sender import BUSY_HINT, SendError, TelegramSender
from fake_telegram import FakeTelegram
from helpers import fake_token

OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
GROUP = {"id": -100555, "type": "group", "title": "Keluarga"}
ARCHIVE = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}
STRANGER = {"id": 222, "type": "private", "first_name": "Tamu"}
OWNER_USER = {"id": 111, "is_bot": False, "first_name": "Pemilik"}
STRANGER_USER = {"id": 222, "is_bot": False, "first_name": "Tamu"}


class Clock:
    """Jam monotonic tiruan: bisa dimajukan dari tes."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def wait_until(condition, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), [OWNER, GROUP, ARCHIVE, STRANGER])
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


def texts(fake: FakeTelegram) -> list[str]:
    return [call["fields"]["text"] for call in fake.sent("sendMessage")]


def test_konstanta_sesuai_rancangan():
    assert POLL_SECONDS == 10
    assert CONFLICT_PAUSE == 60.0
    assert IGNORE_LOG_SECONDS == 3600.0
    assert [name for name, _ in COMMANDS] == ["status", "foto", "rekap", "id"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/status", "status"),
        ("/Status@toko_bot argumen", "status"),
        ("  /FOTO  ", "foto"),
        ("/id@Toko_Bot", "id"),
        ("status", None),
        ("halo /status", None),
        ("/", None),
        ("/@toko_bot", None),
        ("", None),
    ],
)
def test_parse_command(text, expected):
    assert parse_command(text) == expected


def test_pemilik_dilayani_penangan_dan_nomor_urut_maju(sender, fake):
    seen = []
    bot = BotCommands(sender, 111, {"status": lambda message: seen.append(message)})
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    assert [(m.chat_id, m.text, m.sender_id) for m in seen] == [(111, "/status", 111)]
    assert bot.poll_once(wait_seconds=0) == 0
    assert len(seen) == 1
    assert fake.sent("getUpdates")[-1]["fields"]["offset"] == "2"


def test_pesan_yang_menunggu_saat_bot_mulai_dilayani(sender, fake):
    seen = []
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    fake.add_message(OWNER, "/foto", sender=OWNER_USER)
    bot = BotCommands(sender, 111, {"status": seen.append, "foto": seen.append})
    assert bot.poll_once(wait_seconds=0) == 2
    assert [m.text for m in seen] == ["/status", "/foto"]


def test_orang_lain_diabaikan_dan_dicatat_sekali_per_jam(sender, fake, caplog):
    clock = Clock()
    seen = []
    bot = BotCommands(sender, 111, {"status": seen.append}, clock=clock)
    caplog.set_level(logging.INFO, logger="cctvai.bot")
    fake.add_message(STRANGER, "/status", sender=STRANGER_USER)
    fake.add_message(STRANGER, "/status", sender=STRANGER_USER)
    assert bot.poll_once(wait_seconds=0) == 0
    fake.add_message(STRANGER, "/id", sender=STRANGER_USER)
    clock.now += 60
    assert bot.poll_once(wait_seconds=0) == 0
    assert seen == [] and texts(fake) == []
    assert len([r for r in caplog.records if "222" in r.getMessage()]) == 1
    clock.now += IGNORE_LOG_SECONDS
    fake.add_message(STRANGER, "/status", sender=STRANGER_USER)
    bot.poll_once(wait_seconds=0)
    assert len([r for r in caplog.records if "222" in r.getMessage()]) == 2


def test_postingan_channel_diabaikan(sender, fake):
    seen = []
    bot = BotCommands(sender, 111, {"status": seen.append})
    fake.add_channel_post(ARCHIVE, "/status")
    assert bot.poll_once(wait_seconds=0) == 0
    assert seen == [] and texts(fake) == []


def test_id_di_grup_oleh_pemilik_menjawab_id_grup(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.add_message(GROUP, "/id", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    call = fake.sent("sendMessage")[0]
    assert call["fields"]["chat_id"] == "-100555"
    assert call["fields"]["text"] == "ID chat ini: -100555"


def test_pesan_grup_dari_pemilik_dilayani_penangan(sender, fake):
    seen = []
    bot = BotCommands(sender, 111, {"status": seen.append})
    fake.add_message(GROUP, "/status", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    assert seen[0].chat_id == -100555 and seen[0].chat_kind == "group"


def test_start_dijawab_daftar_perintah(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.add_message(OWNER, "/start", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    assert texts(fake) == [HELP_TEXT]
    for name, _ in COMMANDS:
        assert "/" + name in HELP_TEXT


def test_perintah_tak_dikenal_dijawab_petunjuk(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.add_message(OWNER, "/jual", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    assert texts(fake) == ["Perintah tidak dikenal. Kirim /start untuk melihat daftar perintah."]


def test_perintah_yang_penangannya_belum_dipasang_dianggap_tak_dikenal(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.add_message(OWNER, "/foto", sender=OWNER_USER)
    bot.poll_once(wait_seconds=0)
    assert texts(fake) == ["Perintah tidak dikenal. Kirim /start untuk melihat daftar perintah."]


def test_teks_biasa_dari_pemilik_tidak_dijawab(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.add_message(OWNER, "selamat pagi", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 0
    assert texts(fake) == []


def test_nama_bot_dan_huruf_besar_dikenali(sender, fake):
    seen = []
    bot = BotCommands(sender, 111, {"status": seen.append})
    fake.add_message(OWNER, "/Status@toko_bot", sender=OWNER_USER)
    fake.add_message(OWNER, "/STATUS lengkap", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 2
    assert len(seen) == 2


def test_penangan_galat_dijawab_disamarkan_dan_tidak_diulang(sender, fake, caplog):
    calls = []

    def broken(message):
        calls.append(message)
        raise RuntimeError("kamera putus token " + fake_token())

    bot = BotCommands(sender, 111, {"status": broken})
    caplog.set_level(logging.WARNING, logger="cctvai.bot")
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 1
    reply = texts(fake)[0]
    assert reply.startswith("Perintah /status gagal: kamera putus token ")
    assert fake_token() not in reply
    assert any("status" in r.getMessage() for r in caplog.records)
    assert fake_token() not in caplog.text
    assert bot.poll_once(wait_seconds=0) == 0
    assert len(calls) == 1


def test_galat_penangan_tidak_menghentikan_perintah_berikutnya(sender, fake):
    seen = []

    def broken(message):
        raise ValueError("rusak")

    bot = BotCommands(sender, 111, {"status": broken, "foto": seen.append})
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    fake.add_message(OWNER, "/foto", sender=OWNER_USER)
    assert bot.poll_once(wait_seconds=0) == 2
    assert len(seen) == 1


def test_konflik_409_naik_sebagai_pesan_sibuk(sender, fake):
    bot = BotCommands(sender, 111, {})
    fake.fail_next(409, "Conflict: terminated by other getUpdates request", method="getUpdates")
    with pytest.raises(SendError) as caught:
        bot.poll_once(wait_seconds=0)
    assert str(caught.value) == BUSY_HINT


def test_start_memasang_menu_perintah_dan_melayani(sender, fake):
    seen = []
    bot = BotCommands(sender, 111, {"status": seen.append})
    bot.poll_seconds = 0
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    bot.start()
    try:
        assert wait_until(lambda: seen and fake.sent("setMyCommands"))
        assert len(fake.sent("setMyCommands")) == 1
        thread = [t for t in threading.enumerate() if t.name == "bot"]
        assert len(thread) == 1 and thread[0].daemon
    finally:
        bot.stop()
    assert not [t for t in threading.enumerate() if t.name == "bot"]


def test_penangan_dipanggil_di_utas_bot(sender, fake):
    names = []
    bot = BotCommands(sender, 111, {"status": lambda m: names.append(threading.current_thread().name)})
    bot.poll_seconds = 0
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    bot.start()
    try:
        assert wait_until(lambda: names)
    finally:
        bot.stop()
    assert names == ["bot"]


def test_galat_menu_perintah_hanya_dicatat_dan_bot_tetap_melayani(sender, fake, caplog):
    seen = []
    caplog.set_level(logging.WARNING, logger="cctvai.bot")
    fake.fail_next(400, "Bad Request: coba lagi nanti", method="setMyCommands")
    bot = BotCommands(sender, 111, {"status": seen.append})
    bot.poll_seconds = 0
    fake.add_message(OWNER, "/status", sender=OWNER_USER)
    bot.start()
    try:
        assert wait_until(lambda: seen)
    finally:
        bot.stop()
    assert any("Menu perintah" in r.getMessage() for r in caplog.records)


def test_stop_aman_sebelum_start_dan_dipanggil_berkali_kali(sender):
    bot = BotCommands(sender, 111, {})
    bot.stop()
    bot.poll_seconds = 0
    bot.start()
    bot.stop()
    bot.stop()
    assert not [t for t in threading.enumerate() if t.name == "bot"]


def test_stop_menghentikan_utas_dalam_batas_wajar(sender, fake):
    bot = BotCommands(sender, 111, {})
    bot.poll_seconds = 1
    bot.start()
    time.sleep(0.3)
    began = time.monotonic()
    bot.stop()
    assert time.monotonic() - began < 1 + 5
    assert not [t for t in threading.enumerate() if t.name == "bot"]


class BrokenSender:
    """Pengirim tiruan: tiap polling menaikkan galat berikutnya dari daftar (None = berhasil), lalu menjawab kosong."""

    def __init__(self, errors: list[SendError]) -> None:
        self.errors = list(errors)
        self.polls = 0

    def set_commands(self, commands) -> None:
        pass

    def poll_messages(self, offset=None, wait_seconds=20):
        self.polls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        time.sleep(0.01)
        return [], offset

    def send_message(self, chat_id, text) -> None:
        pass


def run_with_recorded_pauses(sender, polls: int) -> list[float]:
    """Jalankan utas bot dengan fungsi jeda tiruan sampai sejumlah polling selesai. Mengembalikan lama tiap jeda."""
    pauses: list[float] = []
    bot = BotCommands(sender, 111, {})
    done = threading.Event()

    def fake_pause(seconds: float) -> bool:
        pauses.append(seconds)
        if sender.polls >= polls:
            done.set()
            return True
        return False

    bot.pause = fake_pause
    bot.poll_seconds = 0
    bot.start()
    try:
        assert done.wait(5)
    finally:
        bot.stop()
    return pauses


def test_jaringan_putus_jeda_bertingkat_tanpa_mematikan_utas():
    network = SendError("network", "Internet atau Telegram sedang tidak terjangkau.")
    sender = BrokenSender([network] * 6)
    pauses = run_with_recorded_pauses(sender, polls=6)
    assert pauses == [5, 15, 30, 60, 60, 60]


def test_jeda_bertingkat_mulai_dari_awal_sesudah_berhasil():
    network = SendError("network", "putus")
    sender = BrokenSender([network, None, network])
    pauses = run_with_recorded_pauses(sender, polls=3)
    assert pauses == [5, 5]


def test_konflik_dicatat_sekali_lalu_jeda_panjang(caplog):
    caplog.set_level(logging.WARNING, logger="cctvai.bot")
    conflict = SendError("other", BUSY_HINT)
    sender = BrokenSender([conflict, conflict, conflict])
    pauses = run_with_recorded_pauses(sender, polls=3)
    assert pauses == [CONFLICT_PAUSE] * 3
    assert len([r for r in caplog.records if BUSY_HINT in r.getMessage()]) == 1
