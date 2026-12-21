from __future__ import annotations

import asyncio

import pytest

from cctvai.sender import ChatInfo, SendError, TelegramSender
from fake_telegram import FakeTelegram
from helpers import fake_token

OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
ARCHIVE = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), [OWNER, ARCHIVE])
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


def test_cek_token_mengembalikan_nama_bot(sender):
    assert sender.check() == "@uji_bot"


def test_token_salah_digolongkan(fake):
    wrong = "987654321:" + "B" * 35
    client = TelegramSender(wrong, base_url=fake.base_url)
    try:
        with pytest.raises(SendError) as caught:
            client.check()
    finally:
        client.close()
    assert caught.value.kind == "token"
    assert "@BotFather" in str(caught.value)
    assert wrong not in str(caught.value)


def test_chat_tidak_ditemukan_digolongkan(sender):
    with pytest.raises(SendError) as caught:
        sender.send_message(999, "halo")
    assert caught.value.kind == "chat"
    assert "telegram-id" in str(caught.value)
    with pytest.raises(SendError) as again:
        sender.chat_info(999)
    assert again.value.kind == "chat"


def test_info_chat(sender):
    assert sender.chat_info(111) == ChatInfo(111, "private", "Budi")
    assert sender.chat_info(-1001234567890) == ChatInfo(-1001234567890, "channel", "Arsip CCTV")


def test_video_terkirim_dengan_keterangan_dan_ukuran(sender, fake, tmp_path):
    clip = tmp_path / "20261217-080100.mp4"
    clip.write_bytes(bytes(range(256)) * 40 + b"\r\n\r\n--akhir\r\n")
    sender.send_video(-1001234567890, clip, "Kamera Depan | 17 Des 2026 08:01:00", duration=60, width=1280, height=720)
    call = fake.sent("sendVideo")[0]
    assert call["fields"]["chat_id"] == "-1001234567890"
    assert call["fields"]["caption"] == "Kamera Depan | 17 Des 2026 08:01:00"
    assert call["fields"]["supports_streaming"] == "true"
    assert (call["fields"]["duration"], call["fields"]["width"], call["fields"]["height"]) == ("60", "1280", "720")
    assert call["files"]["video"] == {"filename": "20261217-080100.mp4", "size": clip.stat().st_size}


def test_berkas_tidak_ada_menjadi_galat_jelas(sender, tmp_path):
    with pytest.raises(SendError) as caught:
        sender.send_video(111, tmp_path / "hilang.mp4")
    assert caught.value.kind == "missing"
    assert "hilang.mp4" in str(caught.value)


def test_berkas_terkunci_bukan_berkas_hilang(sender, tmp_path):
    # Membuka folder sebagai berkas ditolak sistem dengan cara yang sama seperti berkas yang sedang dikunci program lain.
    locked = tmp_path / "terkunci.mp4"
    locked.mkdir()
    with pytest.raises(SendError) as caught:
        sender.send_video(111, locked)
    assert caught.value.kind == "other"
    assert "terkunci.mp4" in str(caught.value)


@pytest.mark.parametrize(
    "description",
    [
        "Bad Request: not enough rights to send videos to the chat",
        "Bad Request: need administrator rights in the channel chat",
        "Bad Request: CHAT_WRITE_FORBIDDEN",
    ],
)
def test_hak_kirim_ditolak_digolongkan_chat(sender, fake, tmp_path, description):
    clip = tmp_path / "klip.mp4"
    clip.write_bytes(b"x" * 100)
    fake.fail_next(400, description, method="sendVideo")
    with pytest.raises(SendError) as caught:
        sender.send_video(111, clip)
    assert caught.value.kind == "chat"
    assert "admin" in str(caught.value)


def test_jeda_dari_telegram_diteruskan(sender, fake):
    fake.fail_next(429, "Too Many Requests: retry after 7", method="sendMessage", retry_after=7)
    with pytest.raises(SendError) as caught:
        sender.send_message(111, "halo")
    assert caught.value.kind == "flood"
    assert caught.value.retry_after == 7
    sender.send_message(111, "halo lagi")
    assert [call["fields"]["text"] for call in fake.sent("sendMessage")] == ["halo lagi"]


def test_berkas_terlalu_besar_digolongkan(sender, fake, tmp_path):
    clip = tmp_path / "besar.mp4"
    clip.write_bytes(b"x" * 100)
    fake.fail_next(413, "Request Entity Too Large", method="sendVideo")
    with pytest.raises(SendError) as caught:
        sender.send_video(111, clip)
    assert caught.value.kind == "too_large"


def test_server_bermasalah_digolongkan_jaringan(sender, fake):
    fake.fail_next(502, "Bad Gateway", method="sendMessage")
    with pytest.raises(SendError) as caught:
        sender.send_message(111, "halo")
    assert caught.value.kind == "network"


def test_internet_putus_digolongkan_jaringan(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    fake.close()
    try:
        with pytest.raises(SendError) as caught:
            client.send_message(111, "halo")
    finally:
        client.close()
    assert caught.value.kind == "network"


def test_pesan_teks_disamarkan(sender, fake):
    sender.send_message(111, "kamera rtsp://admin:rahasia@10.0.0.5/x putus")
    assert fake.sent("sendMessage")[0]["fields"]["text"] == "kamera rtsp://admin:***@10.0.0.5/x putus"


def test_lihat_chat_dari_pesan_masuk(sender, fake):
    fake.add_message(OWNER)
    fake.add_message(OWNER, "halo lagi")
    fake.add_channel_post(ARCHIVE)
    chats, offset = sender.poll_chats(wait_seconds=0)
    assert chats == [ChatInfo(111, "private", "Budi"), ChatInfo(-1001234567890, "channel", "Arsip CCTV")]
    assert offset == 4
    assert sender.poll_chats(offset, wait_seconds=0) == ([], 4)


def test_dihentikan_di_tengah_kirim_membatalkan_pekerjaan(sender):
    state = {"finished": False, "cancelled": False}

    async def slow():
        try:
            await asyncio.sleep(5)
            state["finished"] = True
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    def interrupt():
        raise KeyboardInterrupt

    assert sender.check() == "@uji_bot"
    sender._loop.call_later(0.05, interrupt)
    with pytest.raises(KeyboardInterrupt):
        sender._call(slow)
    assert state == {"finished": False, "cancelled": True}
    assert sender.check() == "@uji_bot"
