"""Mencari alat luar (FFmpeg, MediaMTX) dan memberi petunjuk pasang yang jelas bila belum ada."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from .errors import KitError

MEDIAMTX_VERSION = "1.22.1"
MEDIAMTX_ENV = "CCTVAI_MEDIAMTX"
FFMPEG_HINT = (
    "FFmpeg belum terpasang atau belum masuk PATH. Di Windows jalankan perintah ini, "
    "lalu tutup dan buka lagi jendela terminal: winget install --id Gyan.FFmpeg -e"
)


def tools_dir(data_dir: Path) -> Path:
    return data_dir / "alat"


def mediamtx_path(data_dir: Path) -> Path:
    return tools_dir(data_dir) / "mediamtx" / ("mediamtx.exe" if os.name == "nt" else "mediamtx")


def _find(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise KitError(FFMPEG_HINT)
    return found


def find_ffmpeg() -> str:
    return _find("ffmpeg")


def find_ffprobe() -> str:
    return _find("ffprobe")


def find_mediamtx(data_dir: Path) -> str:
    """Urutan cari: variabel CCTVAI_MEDIAMTX, folder data, lalu PATH."""
    override = os.environ.get(MEDIAMTX_ENV)
    if override and Path(override).is_file():
        return override
    local = mediamtx_path(data_dir)
    if local.is_file():
        return str(local)
    found = shutil.which("mediamtx")
    if found:
        return found
    raise KitError("MediaMTX belum ada. Jalankan dulu: python -m cctvai pasang")
