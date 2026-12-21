"""Perintah jalan: rekam, deteksi, alarm, rekap harian, dashboard, dan bot Telegram dalam satu program."""
from __future__ import annotations

import argparse
import threading

from ..config import load_config
from . import add_config_argument
from .rekam import summary

NAME = "jalan"
HELP = "Jalankan semuanya: rekam, deteksi, alarm, rekap harian, dashboard, dan bot Telegram"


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
    # Pustaka berat (web, deteksi) baru dimuat di sini, supaya perintah lain tetap jalan walau pustakanya bermasalah.
    from .. import runner

    counts = runner.run_all(config, threading.Event(), duration=args.durasi)
    print(summary(counts))
    return 0
