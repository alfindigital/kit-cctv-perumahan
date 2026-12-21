"""Alat bantu tes Ctrl+C. Menjalankan `python -m cctvai` apa adanya, kecuali dua hal: klip dikirim ke server
Telegram tiruan dan hub memakai port acak, supaya tes tidak menyentuh Telegram sungguhan atau kit yang sedang jalan.

Pemakaian: python jalankan_rekam.py ALAMAT_TELEGRAM_TIRUAN PORT_HUB rekam --pengaturan BERKAS
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cctvai import cli  # noqa: E402
from cctvai.commands import rekam  # noqa: E402
from cctvai.sender import TelegramSender  # noqa: E402
from cctvai.supervisor import run_recording  # noqa: E402


def main(argv: list[str]) -> int:
    base_url, hub_port, command = argv[0], int(argv[1]), argv[2:]
    if os.name == "nt":
        # Program yang menjalankan tes bisa mewariskan keadaan "abaikan Ctrl+C" ke proses ini (terbukti 17 Des 2026:
        # tanpa baris ini tombolnya tidak sampai). Jendela konsol biasa tidak begitu, jadi keadaan bawaan dipulihkan.
        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)

    def run_with_test_endpoints(config, stop, **options):
        sender = TelegramSender(config.telegram.token, base_url=base_url)
        try:
            return run_recording(config, stop, sender=sender, hub_port=hub_port, **options)
        finally:
            sender.close()

    rekam.run_recording = run_with_test_endpoints
    return cli.main(command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
