from __future__ import annotations

import shutil

import pytest

from cctvai import tools
from cctvai.errors import KitError


def test_ffmpeg_tidak_ada_memberi_petunjuk_pasang(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    for finder in (tools.find_ffmpeg, tools.find_ffprobe):
        with pytest.raises(KitError) as caught:
            finder()
        assert "winget install" in str(caught.value)


def test_ffmpeg_ditemukan_di_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: f"C:/alat/{name}.exe")
    assert tools.find_ffmpeg() == "C:/alat/ffmpeg.exe"
    assert tools.find_ffprobe() == "C:/alat/ffprobe.exe"


def test_mediamtx_dicari_di_folder_data_lalu_path(tmp_path, monkeypatch):
    monkeypatch.delenv(tools.MEDIAMTX_ENV, raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(KitError) as caught:
        tools.find_mediamtx(tmp_path)
    assert "python -m cctvai pasang" in str(caught.value)
    monkeypatch.setattr(shutil, "which", lambda name: "C:/alat/mediamtx.exe")
    assert tools.find_mediamtx(tmp_path) == "C:/alat/mediamtx.exe"
    local = tools.mediamtx_path(tmp_path)
    local.parent.mkdir(parents=True)
    local.write_bytes(b"x")
    assert tools.find_mediamtx(tmp_path) == str(local)


def test_lokasi_mediamtx_bisa_ditentukan_lewat_variabel(tmp_path, monkeypatch):
    chosen = tmp_path / "mediamtx-pilihan.exe"
    chosen.write_bytes(b"x")
    monkeypatch.setenv(tools.MEDIAMTX_ENV, str(chosen))
    assert tools.find_mediamtx(tmp_path / "data") == str(chosen)
    monkeypatch.setenv(tools.MEDIAMTX_ENV, str(tmp_path / "tidak-ada.exe"))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(KitError):
        tools.find_mediamtx(tmp_path / "data")
