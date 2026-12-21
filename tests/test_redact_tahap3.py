"""Tes tahap 3 untuk catatan layar: jendela konsol yang tertahan tidak boleh menahan utas kerja."""
from __future__ import annotations

import io
import logging
import subprocess
import sys
import threading
from pathlib import Path

from cctvai import redact

KIT = Path(__file__).resolve().parents[1]


class HeldScreen(io.StringIO):
    """Layar seperti jendela konsol lama Windows yang teksnya sedang dipilih: tulisan menunggu sampai dilepas."""

    def __init__(self) -> None:
        super().__init__()
        self.held = threading.Event()
        self.released = threading.Event()

    def write(self, text: str) -> int:
        self.held.set()
        self.released.wait(10)
        return super().write(text)


def test_utas_kerja_tidak_ikut_tertahan_saat_layar_konsol_tertahan(monkeypatch):
    screen = HeldScreen()
    monkeypatch.setattr(sys, "stderr", screen)
    redact.setup_logging()
    log = logging.getLogger("cctvai.tes")
    try:
        threading.Thread(target=log.warning, args=("baris pertama",), daemon=True).start()
        assert screen.held.wait(5)
        worker = threading.Thread(target=lambda: [log.warning("baris %d", n) for n in range(3)], daemon=True)
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
    finally:
        screen.released.set()
    redact.flush_logging()
    messages = [line.split(" ", 2)[2] for line in screen.getvalue().splitlines()]
    assert messages == ["baris pertama", "baris 0", "baris 1", "baris 2"]


def test_catatan_terakhir_tetap_tertulis_saat_program_selesai():
    code = (
        "import logging\n"
        "from cctvai.redact import setup_logging\n"
        "setup_logging()\n"
        "log = logging.getLogger('cctvai.tes')\n"
        "for number in range(2000):\n"
        "    log.info('baris %d', number)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=KIT, capture_output=True, text=True, timeout=60)
    lines = result.stderr.splitlines()
    assert len(lines) == 2000
    assert lines[-1].endswith("INFO baris 1999")
