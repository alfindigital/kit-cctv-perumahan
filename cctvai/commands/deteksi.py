"""Perintah deteksi: kenali orang dan kendaraan di semua kamera dan cetak kejadiannya sampai dihentikan."""
from __future__ import annotations

import argparse
import threading

from ..config import load_config
from ..detect_loop import run_detection
from . import add_config_argument

NAME = "deteksi"
HELP = "Jalankan deteksi dan cetak kejadian"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    parser.add_argument(
        "--durasi",
        type=float,
        default=None,
        metavar="DETIK",
        help="Berhenti sendiri setelah sekian detik (bawaan: jalan terus sampai Ctrl+C)",
    )


def run(args: argparse.Namespace) -> int:
    config = load_config(args.pengaturan)
    started = run_detection(config, threading.Event(), duration=args.durasi)
    print(f"Selesai. Kejadian yang mulai selama berjalan: {started}.")
    return 0
