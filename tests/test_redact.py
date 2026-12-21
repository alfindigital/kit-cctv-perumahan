from __future__ import annotations

import io
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from cctvai.redact import MASK, RedactingFormatter, clear_secrets, redact, register_secret
from helpers import fake_token

KIT = Path(__file__).resolve().parents[1]


def test_sandi_di_alamat_rtsp_disamarkan():
    text = "buka rtsp://admin:rahasia@192.168.1.50:8554/Streaming/Channels/101"
    assert redact(text) == "buka rtsp://admin:***@192.168.1.50:8554/Streaming/Channels/101"


def test_sandi_berisi_tanda_at_tetap_tersamar_utuh():
    url = "rtsp://admin:" + "p@ss" + "@10.0.0.2/x"
    assert redact(url) == "rtsp://admin:***@10.0.0.2/x"


def test_alamat_tanpa_sandi_tidak_berubah():
    text = "rtsp://127.0.0.1:8554/depan dan http://localhost:8889/depan/whep"
    assert redact(text) == text


def test_token_bot_disamarkan_juga_di_dalam_alamat():
    token = fake_token()
    cleaned = redact(f"POST https://api.telegram.org/bot{token}/sendVideo dan token {token}")
    assert token not in cleaned
    assert cleaned.count(MASK) == 2


def test_rahasia_terdaftar_disamarkan_di_mana_pun():
    register_secret("kunci-sangat-rahasia")
    assert redact("nilai=kunci-sangat-rahasia;") == "nilai=***;"
    clear_secrets()
    assert redact("nilai=kunci-sangat-rahasia;") == "nilai=kunci-sangat-rahasia;"


def test_rahasia_pendek_tidak_didaftarkan():
    register_secret("abc")
    assert redact("abc abcd") == "abc abcd"


def test_pemformat_catatan_menyamarkan_pesan_dan_jejak_galat():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    logger = logging.getLogger("uji.redact")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            raise RuntimeError("gagal buka rtsp://admin:rahasia@10.0.0.9/x")
        except RuntimeError:
            logger.exception("kamera %s", "rtsp://admin:rahasia@10.0.0.9/x")
    finally:
        logger.removeHandler(handler)
    output = stream.getvalue()
    assert "rahasia" not in output
    assert "rtsp://admin:***@10.0.0.9/x" in output
    assert "RuntimeError" in output


@pytest.mark.parametrize("in_thread", [False, True], ids=["utama", "utas"])
def test_jejak_galat_tak_terduga_disamarkan(in_thread):
    # Galat yang lolos sampai Python mencetak jejaknya sendiri tetap tidak boleh membocorkan kata sandi kamera.
    secret = "sandi-kamera-9"
    code = (
        "import threading\n"
        "from cctvai.redact import register_secret, setup_logging\n"
        "setup_logging()\n"
        f"register_secret({secret!r})\n"
        "def crash():\n"
        f"    raise RuntimeError('gagal memakai ' + {secret!r})\n"
        f"if {in_thread!r}:\n"
        "    worker = threading.Thread(target=crash)\n"
        "    worker.start()\n"
        "    worker.join()\n"
        "else:\n"
        "    crash()\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=KIT, capture_output=True, text=True, timeout=60)
    assert "RuntimeError" in result.stderr
    assert secret not in result.stderr
    assert MASK in result.stderr
