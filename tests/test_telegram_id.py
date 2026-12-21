from __future__ import annotations

import pytest

from cctvai import cli
from cctvai.commands import telegram_id
from cctvai.sender import TelegramSender
from fake_telegram import FakeTelegram
from helpers import fake_token


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token())
    yield server
    server.close()


@pytest.fixture
def sender(fake):
    client = TelegramSender(fake_token(), base_url=fake.base_url)
    yield client
    client.close()


def test_id_chat_dicetak(sender, fake, capsys):
    fake.add_message({"id": 111, "type": "private", "first_name": "Bud\u00ef"})
    fake.add_channel_post({"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"})
    assert telegram_id.show_chats(sender, 5) == 0
    out = capsys.readouterr().out
    assert "Bot @uji_bot siap" in out
    assert "ID chat: 111" in out and "chat pribadi" in out
    assert "ID chat: -1001234567890" in out and "channel" in out and "Arsip CCTV" in out
    assert "chat_pemilik = 111" in out
    assert out.isascii()


def test_tanpa_pesan_memberi_petunjuk(sender, capsys):
    assert telegram_id.show_chats(sender, 1, poll_seconds=1) == 1
    assert "Belum ada pesan masuk dalam 1 detik" in capsys.readouterr().out


def test_perintah_butuh_token(tmp_path, capsys):
    config = tmp_path / "pengaturan.ini"
    config.write_text("[telegram]\ntoken =\n", encoding="utf-8")
    assert cli.main(["telegram-id", "--pengaturan", str(config)]) == 2
    assert "@BotFather" in capsys.readouterr().err
