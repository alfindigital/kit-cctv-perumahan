"""Satu berkas per perintah. Tiap modul wajib punya NAME, HELP, add_arguments(parser), dan run(args)."""
from __future__ import annotations

import argparse
from pathlib import Path

from ..config import peek_data_dir

DEFAULT_CONFIG = "pengaturan.ini"


def add_config_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pengaturan",
        default=DEFAULT_CONFIG,
        metavar="BERKAS",
        help="Lokasi berkas pengaturan (bawaan: pengaturan.ini di folder ini)",
    )


def add_data_dir_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--folder-data",
        default=None,
        metavar="FOLDER",
        help="Folder data (bawaan: mengikuti pengaturan.ini, atau folder 'data')",
    )


def resolve_data_dir(args: argparse.Namespace) -> Path:
    """Folder data untuk perintah yang boleh jalan sebelum pengaturan lengkap (pasang, tiruan)."""
    chosen = getattr(args, "folder_data", None)
    if chosen:
        return Path(chosen).resolve()
    return peek_data_dir(getattr(args, "pengaturan", DEFAULT_CONFIG))
