"""NOTICE.md wajib menyebut semua komponen pihak ketiga yang dipakai kit."""
from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

from cctvai.tools import MEDIAMTX_VERSION

KIT = Path(__file__).resolve().parents[1]


def notice_text() -> str:
    return (KIT / "NOTICE.md").read_text(encoding="utf-8")


def requirement_names() -> list[str]:
    names = []
    for file_name in ("requirements.txt", "requirements-dev.txt"):
        for line in (KIT / file_name).read_text(encoding="utf-8").splitlines():
            found = re.match(r"^([A-Za-z0-9_.-]+)(\[[^\]]*\])?==", line.strip())
            if found:
                names.append(found.group(1).lower())
    return names


def test_semua_pustaka_di_requirements_disebut():
    notice = notice_text().lower()
    names = requirement_names()
    assert len(names) == 8
    assert [name for name in names if name not in notice] == []


def test_alat_dan_model_disebut_bersama_lisensinya():
    notice = notice_text()
    assert f"MediaMTX v{MEDIAMTX_VERSION}" in notice
    for word in ("FFmpeg", "YOLOX", "Apache-2.0", "MIT", "LGPL-3.0", "BSD-3-Clause"):
        assert word in notice


def test_video_contoh_disebut_sumber_dan_lisensinya():
    notice = notice_text()
    assert "contoh/video-contoh.mp4" in notice
    assert notice.count("https://commons.wikimedia.org/wiki/File:") == 2
    assert notice.count("CC0 1.0") >= 2


def test_bot_telegram_dipasang_bersama_penjadwalnya():
    # Spec 4.2: python-telegram-bot dengan ekstra job-queue (rekap harian memakai penjadwal APScheduler).
    lines = (KIT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("python-telegram-bot[job-queue]==") for line in lines)
    assert "APScheduler" in notice_text()


def test_lisensi_pustaka_sama_dengan_data_paket_terpasang():
    rows = {}
    for line in notice_text().splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) >= 3:
            rows[cells[0].lower()] = line
    wrong = []
    for name in requirement_names() + ["apscheduler"]:
        expression = importlib.metadata.metadata(name).get("License-Expression") or ""
        for spdx in re.findall(r"[A-Za-z0-9.+-]+", expression):
            if spdx not in {"AND", "OR", "WITH"} and spdx not in rows.get(name, ""):
                wrong.append(f"{name}: {spdx}")
    assert wrong == []
