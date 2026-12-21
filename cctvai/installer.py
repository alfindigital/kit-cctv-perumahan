"""Mengunduh MediaMTX dan model deteksi resmi, mencocokkan sidik jari SHA-256, lalu memasangnya di folder data."""
from __future__ import annotations

import hashlib
import os
import platform
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .errors import KitError
from .models import MODELS, model_path
from .tools import MEDIAMTX_VERSION, mediamtx_path, tools_dir

RELEASE_PAGE = f"https://github.com/bluenviron/mediamtx/releases/tag/v{MEDIAMTX_VERSION}"
RETRY_HINT = "Jalankan lagi: python -m cctvai pasang"


@dataclass(frozen=True)
class Download:
    url: str
    sha256: str


WINDOWS_AMD64 = Download(
    url=(
        f"https://github.com/bluenviron/mediamtx/releases/download/v{MEDIAMTX_VERSION}/"
        f"mediamtx_v{MEDIAMTX_VERSION}_windows_amd64.zip"
    ),
    sha256="6e089bab90e6bc95ac1493665935c27c6f0c317df085785f14ed704c366b80a2",
)


def default_download() -> Download:
    if platform.system() == "Windows" and platform.machine().upper() in {"AMD64", "X86_64"}:
        return WINDOWS_AMD64
    raise KitError(
        f"Pemasangan otomatis baru tersedia untuk Windows 64-bit. Unduh MediaMTX v{MEDIAMTX_VERSION} "
        f"untuk sistem Anda dari {RELEASE_PAGE} lalu taruh berkas programnya di PATH."
    )


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fetch(source: Download, target: Path, timeout: float, what: str) -> None:
    """Unduh ke target sambil menghitung sidik jarinya. Unduhan yang gagal atau tidak cocok tidak ditinggalkan."""
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(source.url, timeout=timeout) as response, open(target, "wb") as out:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        target.unlink(missing_ok=True)
        raise KitError(f"Gagal mengunduh {what} ({exc}). Periksa sambungan internet. {RETRY_HINT}") from None
    if digest.hexdigest() != source.sha256:
        target.unlink(missing_ok=True)
        raise KitError(
            f"Berkas {what} yang terunduh tidak cocok dengan sidik jari resminya, jadi dibatalkan demi keamanan. "
            + RETRY_HINT
        )


def install_mediamtx(data_dir: Path, download: Download | None = None, timeout: float = 60.0) -> Path:
    """Pasang MediaMTX ke <folder_data>/alat/mediamtx. Aman dijalankan berulang."""
    target = mediamtx_path(data_dir)
    marker = target.parent / "VERSI"
    if target.is_file() and marker.is_file() and marker.read_text(encoding="utf-8").strip() == MEDIAMTX_VERSION:
        return target
    source = download or default_download()
    staging = tools_dir(data_dir) / "unduhan"
    staging.mkdir(parents=True, exist_ok=True)
    archive = staging / "mediamtx.zip"
    _fetch(source, archive, timeout, "MediaMTX")
    try:
        with zipfile.ZipFile(archive) as bundle:
            names = set(bundle.namelist())
            if target.name not in names:
                raise KitError("Isi unduhan MediaMTX tidak seperti yang diharapkan (berkas programnya tidak ada).")
            target.parent.mkdir(parents=True, exist_ok=True)
            # Hanya dua nama ini yang ditulis, ke nama tujuan yang tetap, sehingga isi arsip lain tidak bisa keluar folder.
            for name in sorted({target.name, "LICENSE"} & names):
                (target.parent / name).write_bytes(bundle.read(name))
    finally:
        archive.unlink(missing_ok=True)
    marker.write_text(MEDIAMTX_VERSION + "\n", encoding="utf-8")
    return target


def install_model(data_dir: Path, key: str, download: Download | None = None, timeout: float = 60.0) -> Path:
    """Pasang model deteksi bawaan ke <folder_data>/model. Berkas yang sudah cocok tidak diunduh lagi."""
    if key not in MODELS:
        raise KitError(f"Model deteksi '{key}' tidak dikenal. Pilihannya hanya: {', '.join(sorted(MODELS))}")
    info = MODELS[key]
    source = download or Download(url=info.url, sha256=info.sha256)
    target = model_path(data_dir, key)
    if target.is_file() and file_sha256(target) == source.sha256:
        return target
    staging = tools_dir(data_dir) / "unduhan"
    staging.mkdir(parents=True, exist_ok=True)
    partial = staging / info.file_name
    _fetch(source, partial, timeout, "model deteksi")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Dipindah setelah sidik jarinya cocok, jadi berkas model di tempat tujuan tidak pernah setengah jadi.
    os.replace(partial, target)
    return target
