from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from cctvai import cli
from cctvai.commands import rekap
from cctvai.recap import RecapResult
from cctvai.sender import TelegramSender
from cctvai.store import Store
from fake_telegram import FakeTelegram
from helpers import fake_token

SETTINGS = """[telegram]
token = {token}
{chat}
[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://127.0.0.1:9554/utama
"""


@pytest.fixture
def fake():
    server = FakeTelegram(fake_token(), chats=[{"id": 111, "type": "private", "first_name": "Budi"}])
    yield server
    server.close()


@pytest.fixture
def made(monkeypatch, fake):
    """Ganti pembuat pengirim di modul perintah dengan pengirim ke Telegram tiruan; catat pengirim yang dibuat."""
    senders = []

    def make_sender(token):
        client = TelegramSender(token, base_url=fake.base_url)
        senders.append(client)
        return client

    monkeypatch.setattr(rekap, "make_sender", make_sender)
    return senders


def write_settings(tmp_path, token=None, chat="chat_pemilik = 111"):
    path = tmp_path / "pengaturan.ini"
    path.write_text(SETTINGS.format(token=fake_token() if token is None else token, chat=chat), encoding="utf-8")
    return path


def test_tanpa_sekarang_mencetak_petunjuk_dan_keluar_1(tmp_path, capsys, made):
    path = write_settings(tmp_path)
    assert cli.main(["rekap", "--pengaturan", str(path)]) == 1
    out = capsys.readouterr().out
    assert "python -m cctvai jalan" in out and "--sekarang" in out and out.isascii()
    assert made == []


def test_sekarang_mengirim_rekap_ke_chat_pemilik(tmp_path, capsys, made, fake):
    path = write_settings(tmp_path)
    store = Store(tmp_path / "data" / "cctvai.db")
    moment = datetime.now().replace(microsecond=0) - timedelta(hours=2)
    store.add_event("depan", "orang", moment, 0.9)
    store.close()
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 0
    out = capsys.readouterr().out
    assert "Rekap terkirim: 1 kejadian, 1 sorotan, video tidak." in out and out.isascii()
    messages = fake.sent("sendMessage")
    assert len(messages) == 1 and messages[0]["fields"]["chat_id"] == "111"
    assert "orang 1" in messages[0]["fields"]["text"]
    # Rekap manual tidak memajukan rekap terjadwal.
    store = Store(tmp_path / "data" / "cctvai.db")
    try:
        assert store.get_value("rekap_terakhir") is None
    finally:
        store.close()


def test_sekarang_video_yang_tidak_terkirim_dicetak_tidak(tmp_path, capsys, made, monkeypatch):
    class Service:
        def __init__(self, config, store, sender):
            pass

        def run(self, chat_id, scheduled):
            moment = datetime(2026, 12, 19, 22, 0, 0)
            return RecapResult(moment - timedelta(hours=24), moment, 3, 2, Path("rekap.mp4"), False, video_sent=False)

    monkeypatch.setattr(rekap, "RecapService", Service)
    path = write_settings(tmp_path)
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 0
    assert "Rekap terkirim: 3 kejadian, 2 sorotan, video tidak." in capsys.readouterr().out


def test_sekarang_memakai_chat_rekap_bila_diisi(tmp_path, made, fake):
    fake.chats[222] = {"id": 222, "type": "private", "first_name": "Siti"}
    path = write_settings(tmp_path, chat="chat_pemilik = 111\nchat_rekap = 222")
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 0
    assert fake.sent("sendMessage")[0]["fields"]["chat_id"] == "222"


def test_sekarang_tanpa_token_menjelaskan(tmp_path, capsys, made):
    path = write_settings(tmp_path, token="")
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Galat: ") and "[telegram] token" in err
    assert made == []


def test_sekarang_tanpa_tujuan_menjelaskan(tmp_path, capsys, made):
    path = write_settings(tmp_path, chat="")
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 2
    err = capsys.readouterr().err
    assert "chat_rekap" in err and "chat_pemilik" in err
    assert made == []


def test_sekarang_menutup_pengirim_dan_catatan_saat_gagal(tmp_path, capsys, made, fake):
    path = write_settings(tmp_path)
    fake.fail_next(502, "Bad Gateway", method="sendMessage", times=5)
    assert cli.main(["rekap", "--sekarang", "--pengaturan", str(path)]) == 2
    assert capsys.readouterr().err.startswith("Galat: ")
    assert len(made) == 1
    # Catatan sudah ditutup: berkasnya bisa dibuka lagi dan dihapus tanpa terkunci.
    (tmp_path / "data" / "cctvai.db").unlink()
