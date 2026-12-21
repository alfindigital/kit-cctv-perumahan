"""Perintah rekam: rekam semua kamera dan kirim klipnya ke Telegram sampai dihentikan."""
from __future__ import annotations

import argparse
import threading

from ..config import load_config
from ..store import BROKEN, HELD, NEW, SENT
from ..supervisor import run_recording
from . import add_config_argument

NAME = "rekam"
HELP = "Rekam semua kamera dan kirim klipnya ke Telegram"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    parser.add_argument(
        "--durasi",
        type=float,
        default=None,
        metavar="DETIK",
        help="Berhenti sendiri setelah sekian detik (bawaan: jalan terus sampai Ctrl+C)",
    )


def summary(counts: dict[str, int]) -> str:
    """Klip yang ditahan masih menunggu dikirim, jadi dihitung bersama klip baru."""
    waiting = counts.get(NEW, 0) + counts.get(HELD, 0)
    return f"Selesai. Catatan klip: terkirim {counts.get(SENT, 0)}, menunggu kirim {waiting}, rusak {counts.get(BROKEN, 0)}."


def run(args: argparse.Namespace) -> int:
    config = load_config(args.pengaturan)
    print(summary(run_recording(config, threading.Event(), duration=args.durasi)))
    return 0
