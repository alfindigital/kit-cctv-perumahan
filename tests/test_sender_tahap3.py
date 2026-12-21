"""Tes pengirim Telegram tahap 3: foto, pesan masuk, menu perintah, dan batas tunggu per panggilan."""
from __future__ import annotations

import json
import threading

import pytest
import telegram

from cctvai.sender import MEDIA_READ_SECONDS, IncomingMessage, SendError, TelegramSender
from fake_telegram import FakeTelegram
from helpers import fake_token

OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
GROUP = {"id": -100555, "type": "group", "title": "Keluarga"}
ARCHIVE = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}
OWNER_USER = {"id": 111, "is_bot": False, "first_name": "Pemilik"}


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), [OWNER, GROUP, ARCHIVE])
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


def test_batas_tunggu_media_bawaan_120_detik():
    assert MEDIA_READ_SECONDS == 120.0


def test_foto_terkirim_ke_chat_dikenal(sender, fake):
    data = bytes(range(256)) * 8
    sender.send_photo(111, data, "Ada orang", filename="kejadian.jpg")
    call = fake.sent("sendPhoto")[0]
    assert call["fields"]["chat_id"] == "111"
    assert call["fields"]["caption"] == "Ada orang"
    assert call["files"]["photo"] == {"filename": "kejadian.jpg", "size": len(data)}


def test_keterangan_foto_disamarkan(sender, fake):
    sender.send_photo(111, b"x" * 50, "token " + fake_token() + " bocor")
    caption = fake.sent("sendPhoto")[0]["fields"]["caption"]
    assert fake_token() not in caption


def test_foto_ke_chat_tak_dikenal_digolongkan_chat(sender):
    with pytest.raises(SendError) as caught:
        sender.send_photo(999, b"x" * 50, "halo")
    assert caught.value.kind == "chat"


def test_pesan_masuk_dari_pemilik_terbaca_lengkap(sender, fake):
    fake.add_message(GROUP, "/status", sender=OWNER_USER)
    messages, next_offset = sender.poll_messages(wait_seconds=0)
    assert messages == [IncomingMessage(1, -100555, "group", 111, "/status")]
    assert next_offset == 2


def test_pesan_pribadi_tanpa_pengirim_memakai_chat_sebagai_pengirim(sender, fake):
    fake.add_message(OWNER, "halo")
    messages, _ = sender.poll_messages(wait_seconds=0)
    assert (messages[0].chat_kind, messages[0].sender_id) == ("private", 111)


def test_postingan_channel_tidak_muncul_tetapi_nomor_urut_maju(sender, fake):
    fake.add_channel_post(ARCHIVE, "pengumuman")
    fake.add_message(OWNER, "/id", sender=OWNER_USER)
    messages, next_offset = sender.poll_messages(wait_seconds=0)
    assert [m.text for m in messages] == ["/id"]
    assert next_offset == 3
    fake.add_channel_post(ARCHIVE, "lagi")
    messages, next_offset = sender.poll_messages(offset=3, wait_seconds=0)
    assert messages == []
    assert next_offset == 4


def test_pesan_tanpa_teks_dilewati(sender, fake):
    fake.add_message(OWNER, "ada teks", sender=OWNER_USER)
    fake.add_message(OWNER, "", sender=OWNER_USER)
    fake._updates[1]["message"].pop("text")
    messages, next_offset = sender.poll_messages(wait_seconds=0)
    assert [m.text for m in messages] == ["ada teks"]
    assert next_offset == 3


def test_pesan_yang_sudah_dibaca_tidak_muncul_lagi(sender, fake):
    fake.add_message(OWNER, "satu", sender=OWNER_USER)
    first, offset = sender.poll_messages(wait_seconds=0)
    assert [m.text for m in first] == ["satu"]
    fake.add_message(OWNER, "dua", sender=OWNER_USER)
    second, offset2 = sender.poll_messages(offset=offset, wait_seconds=0)
    assert [m.text for m in second] == ["dua"]
    assert offset2 == 3
    empty, offset3 = sender.poll_messages(offset=offset2, wait_seconds=0)
    assert empty == []
    assert offset3 == 3


def test_daftar_perintah_terkirim(sender, fake):
    sender.set_commands([("status", "Keadaan kamera"), ("id", "ID chat ini")])
    call = fake.sent("setMyCommands")[0]
    assert json.loads(call["fields"]["commands"]) == [
        {"command": "status", "description": "Keadaan kamera"},
        {"command": "id", "description": "ID chat ini"},
    ]


def test_video_yang_dijawab_lambat_lulus_dengan_batas_media(fake, tmp_path):
    clip = tmp_path / "klip.mp4"
    clip.write_bytes(b"x" * 100)
    fake.delay("sendVideo", 2.0)
    client = TelegramSender(fake_token(), base_url=fake.base_url, read_timeout=1, media_read_timeout=5)
    try:
        client.send_video(111, clip)
    finally:
        client.close()
    assert len(fake.sent("sendVideo")) == 1


def test_foto_yang_dijawab_lambat_lulus_dengan_batas_media(fake):
    fake.delay("sendPhoto", 2.0)
    client = TelegramSender(fake_token(), base_url=fake.base_url, read_timeout=1, media_read_timeout=5)
    try:
        client.send_photo(111, b"x" * 50, "halo")
    finally:
        client.close()
    assert len(fake.sent("sendPhoto")) == 1


def test_pesan_yang_dijawab_lambat_gagal_jaringan(fake):
    fake.delay("sendMessage", 2.0)
    client = TelegramSender(fake_token(), base_url=fake.base_url, read_timeout=1, media_read_timeout=5)
    try:
        with pytest.raises(SendError) as caught:
            client.send_message(111, "halo")
    finally:
        client.close()
    assert caught.value.kind == "network"


def test_poll_messages_memberi_batas_baca_per_panggilan_untuk_long_poll(fake, monkeypatch):
    # Kolam updates punya batas baca tetap 15 detik, jadi tunggu panjang hanya aman bila batas per panggilan diteruskan ke getUpdates.
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    seen = []
    original = telegram.Bot.get_updates

    async def spy(self, *args, **kwargs):
        seen.append(kwargs)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(telegram.Bot, "get_updates", spy)
    fake.add_message(OWNER, "/id", sender=OWNER_USER)
    try:
        messages, _ = client.poll_messages(wait_seconds=20)
    finally:
        client.close()
    assert [m.text for m in messages] == ["/id"]
    assert seen[0]["timeout"] == 20
    assert seen[0]["read_timeout"] >= 10
