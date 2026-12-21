"""Perintah rekap: kirim rekap kejadian sekarang ke Telegram (rekap harian otomatis dijalankan oleh perintah jalan)."""
from __future__ import annotations

import argparse

from ..config import load_config
from ..errors import KitError
from ..recap import RecapService
from ..sender import TelegramSender
from ..store import Store
from . import add_config_argument

NAME = "rekap"
HELP = "Kirim rekap kejadian sekarang ke Telegram (--sekarang)"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    parser.add_argument(
        "--sekarang",
        action="store_true",
        help="Kirim rekap saat ini juga (tidak mengubah jadwal rekap harian)",
    )


def make_sender(token: str) -> TelegramSender:
    return TelegramSender(token)


def run(args: argparse.Namespace) -> int:
    if not args.sekarang:
        print("Rekap harian dikirim otomatis saat program dijalankan dengan: python -m cctvai jalan")
        print("Untuk mengirim rekap saat ini juga, jalankan: python -m cctvai rekap --sekarang")
        return 1
    config = load_config(args.pengaturan)
    if not config.telegram.token:
        raise KitError("Pengaturan Telegram belum lengkap, isi dulu: [telegram] token (dari @BotFather)")
    chat = config.recap_chat
    if chat is None:
        raise KitError(
            "Pengaturan Telegram belum lengkap, isi dulu: [telegram] chat_rekap atau chat_pemilik "
            "(lihat dengan: python -m cctvai telegram-id)"
        )
    sender = make_sender(config.telegram.token)
    store = None
    try:
        store = Store(config.data_dir / "cctvai.db")
        result = RecapService(config, store, sender).run(chat, scheduled=False)
    finally:
        sender.close()
        if store is not None:
            store.close()
    video = "ya" if result.video_sent else "tidak"
    print(f"Rekap terkirim: {result.events} kejadian, {result.highlights} sorotan, video {video}.")
    return 0
