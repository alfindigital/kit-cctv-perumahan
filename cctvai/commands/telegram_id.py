"""Perintah telegram-id: tunggu satu pesan ke bot, lalu cetak ID chat pengirimnya."""
from __future__ import annotations

import argparse
import time

from ..config import load_config
from ..errors import KitError
from ..sender import TelegramSender
from . import add_config_argument

NAME = "telegram-id"
HELP = "Tunggu satu pesan ke bot lalu cetak ID chat"
KINDS = {"private": "chat pribadi", "group": "grup", "supergroup": "grup", "channel": "channel"}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    parser.add_argument("--tunggu", type=int, default=120, metavar="DETIK", help="Lama menunggu pesan (bawaan 120)")


def plain(text: str) -> str:
    """Nama chat bisa berisi huruf atau emoji yang tidak bisa dicetak konsol Windows; ganti dengan tanda tanya."""
    return text.encode("ascii", "replace").decode("ascii")


def show_chats(sender, wait_seconds: int, poll_seconds: int = 5) -> int:
    name = sender.check()
    print(f"Bot {name} siap. Sekarang kirim pesan apa saja ke bot itu dari Telegram.")
    print("Untuk channel atau grup: jadikan bot admin di sana, lalu kirim satu pesan di channel atau grup itu.")
    deadline = time.monotonic() + wait_seconds
    offset = None
    while time.monotonic() < deadline:
        remaining = max(1, int(deadline - time.monotonic()))
        chats, offset = sender.poll_chats(offset, wait_seconds=min(poll_seconds, remaining))
        if chats:
            for chat in chats:
                kind = KINDS.get(chat.kind, chat.kind)
                print(f"  ID chat: {chat.chat_id}   jenis: {kind}   nama: {plain(chat.title)}")
            print(f"Salin angka ID itu ke pengaturan.ini, contoh: chat_pemilik = {chats[0].chat_id}")
            return 0
    print(f"Belum ada pesan masuk dalam {wait_seconds} detik. Pastikan pesan dikirim ke bot yang benar, lalu ulangi.")
    return 1


def run(args: argparse.Namespace) -> int:
    config = load_config(args.pengaturan)
    if not config.telegram.token:
        raise KitError("Isi dulu [telegram] token di pengaturan.ini dengan token dari @BotFather.")
    sender = TelegramSender(config.telegram.token)
    try:
        return show_chats(sender, args.tunggu)
    finally:
        sender.close()
