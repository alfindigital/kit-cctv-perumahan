"""Perintah pasang: siapkan alat bantu yang dibutuhkan kit."""
from __future__ import annotations

import argparse
import subprocess

from ..config import peek_model
from ..errors import KitError
from ..installer import install_mediamtx, install_model
from ..models import MODELS
from ..tools import MEDIAMTX_VERSION, find_ffmpeg, find_ffprobe, tools_dir
from . import add_config_argument, add_data_dir_argument, resolve_data_dir

NAME = "pasang"
HELP = "Unduh MediaMTX dan model deteksi resmi ke folder data, lalu periksa FFmpeg"
# Model ringan selalu dipasang. Model akurat hanya diunduh bila dipilih di pengaturan.ini.
BASE_MODEL = "ringan"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    add_data_dir_argument(parser)


def read_version(executable: str) -> str:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=20)
    lines = (result.stdout + result.stderr).strip().splitlines()
    return lines[0] if lines else "versi tidak terbaca"


def wanted_models(config_path: str) -> list[str]:
    chosen = peek_model(config_path)
    return [BASE_MODEL] if chosen == BASE_MODEL else [BASE_MODEL, chosen]


def run(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(args)
    print(f"Memasang MediaMTX v{MEDIAMTX_VERSION} ke {tools_dir(data_dir)} ...")
    path = install_mediamtx(data_dir)
    print(f"  MediaMTX siap: {read_version(str(path))}")
    for key in wanted_models(args.pengaturan):
        info = MODELS[key]
        print(f"Menyiapkan model deteksi {key} ({info.file_name}, sekitar {info.size_mb} MB) ...")
        install_model(data_dir, key)
        print(f"  Model deteksi {key} siap.")
    try:
        ffmpeg = find_ffmpeg()
        find_ffprobe()
    except KitError as exc:
        print(f"  {exc}")
        return 1
    print(f"  FFmpeg siap: {ffmpeg}")
    print("Selesai. Berikutnya: python -m cctvai tiruan (kamera tiruan) atau python -m cctvai cek --ip ALAMAT-KAMERA")
    return 0
