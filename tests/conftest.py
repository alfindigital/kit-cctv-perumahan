"""Pengaturan bersama untuk semua tes."""
from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest

from cctvai.redact import clear_secrets

KIT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolate_globals():
    """Kembalikan pengaturan catatan, penangkap galat, dan daftar rahasia setelah tiap tes."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    hook, thread_hook = sys.excepthook, threading.excepthook
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    sys.excepthook, threading.excepthook = hook, thread_hook
    clear_secrets()


@pytest.fixture(scope="session")
def tools_ready():
    """Untuk tes integrasi: FFmpeg dan MediaMTX sungguhan harus ada. Bila tidak ada, tes GAGAL (bukan dilewati)."""
    exe = KIT / "data" / "alat" / "mediamtx" / ("mediamtx.exe" if os.name == "nt" else "mediamtx")
    if not exe.is_file():
        pytest.fail("MediaMTX belum terpasang. Jalankan dulu dari folder kit: python -m cctvai pasang")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("FFmpeg belum terpasang atau belum masuk PATH.")
    previous = os.environ.get("CCTVAI_MEDIAMTX")
    os.environ["CCTVAI_MEDIAMTX"] = str(exe)
    yield exe
    if previous is None:
        os.environ.pop("CCTVAI_MEDIAMTX", None)
    else:
        os.environ["CCTVAI_MEDIAMTX"] = previous


@pytest.fixture(scope="session")
def model_ready():
    """Untuk tes integrasi deteksi: model ringan sungguhan harus ada di kit/data. Mengembalikan folder data itu."""
    data_dir = KIT / "data"
    if not (data_dir / "model" / "yolox_tiny.onnx").is_file():
        pytest.fail("Model deteksi belum terpasang. Jalankan dulu dari folder kit: python -m cctvai pasang")
    return data_dir


@pytest.fixture(scope="session")
def accurate_ready(model_ready):
    """Model akurat hanya diunduh bila dipilih di pengaturan, jadi tes yang memakainya meminta dipasang dulu."""
    if not (model_ready / "model" / "yolox_s.onnx").is_file():
        pytest.fail(
            "Model akurat belum terpasang. Dari folder kit, tulis berkas data/akurat.ini berisi dua baris "
            "'[deteksi]' dan 'model = akurat', lalu jalankan: "
            "python -m cctvai pasang --pengaturan data/akurat.ini --folder-data data"
        )
    return model_ready
