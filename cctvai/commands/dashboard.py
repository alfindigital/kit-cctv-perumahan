"""Perintah dashboard: halaman web untuk menonton kamera, melihat Tampilan AI dan kejadian, serta menggerakkan kamera."""
from __future__ import annotations

import argparse
import threading

from ..config import load_config
from . import add_config_argument

NAME = "dashboard"
HELP = "Buka dashboard web: tayangan langsung, Tampilan AI, kejadian hari ini, dan tombol gerak"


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
    # Pustaka web baru dimuat di sini, supaya perintah lain tetap jalan walau pustaka dashboard bermasalah.
    from .. import dashboard

    dashboard.run_dashboard(config, threading.Event(), duration=args.durasi)
    print("Dashboard ditutup.")
    return 0
