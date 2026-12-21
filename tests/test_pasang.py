from __future__ import annotations

import pytest

from cctvai import cli
from cctvai.commands import pasang
from cctvai.errors import KitError


@pytest.fixture
def models(monkeypatch):
    """Pemasangan model diganti pencatat, supaya tes tidak pernah mengunduh berkas sungguhan."""
    asked: list[str] = []
    monkeypatch.setattr(pasang, "install_model", lambda data_dir, key: asked.append(key) or data_dir / "model" / key)
    return asked


def test_pasang_berhasil(monkeypatch, tmp_path, capsys, models):
    monkeypatch.setattr(pasang, "install_mediamtx", lambda data_dir: data_dir / "alat" / "mediamtx" / "mediamtx.exe")
    monkeypatch.setattr(pasang, "read_version", lambda executable: "v1.22.1")
    monkeypatch.setattr(pasang, "find_ffmpeg", lambda: "C:/alat/ffmpeg.exe")
    monkeypatch.setattr(pasang, "find_ffprobe", lambda: "C:/alat/ffprobe.exe")
    assert cli.main(["pasang", "--folder-data", str(tmp_path), "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 0
    out = capsys.readouterr().out
    assert "MediaMTX siap: v1.22.1" in out
    assert "Model deteksi ringan siap." in out
    assert "FFmpeg siap" in out
    assert models == ["ringan"]
    assert out.isascii()


def test_pasang_melaporkan_ffmpeg_yang_belum_ada(monkeypatch, tmp_path, capsys, models):
    def missing():
        raise KitError("FFmpeg belum terpasang. Jalankan: winget install --id Gyan.FFmpeg -e")

    monkeypatch.setattr(pasang, "install_mediamtx", lambda data_dir: data_dir / "mediamtx.exe")
    monkeypatch.setattr(pasang, "read_version", lambda executable: "v1.22.1")
    monkeypatch.setattr(pasang, "find_ffmpeg", missing)
    assert cli.main(["pasang", "--folder-data", str(tmp_path), "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 1
    assert "winget install" in capsys.readouterr().out
    assert models == ["ringan"]


def test_folder_data_mengikuti_pengaturan_bila_tidak_disebut(monkeypatch, tmp_path, capsys, models):
    seen = []
    config = tmp_path / "pengaturan.ini"
    config.write_text("[umum]\nfolder_data = gudang\n", encoding="utf-8")
    monkeypatch.setattr(pasang, "install_mediamtx", lambda data_dir: seen.append(data_dir) or data_dir / "mediamtx.exe")
    monkeypatch.setattr(pasang, "read_version", lambda executable: "v1.22.1")
    monkeypatch.setattr(pasang, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(pasang, "find_ffprobe", lambda: "ffprobe")
    assert cli.main(["pasang", "--pengaturan", str(config)]) == 0
    assert seen == [(tmp_path / "gudang").resolve()]


def test_model_akurat_ikut_dipasang_bila_dipilih_di_pengaturan(monkeypatch, tmp_path, capsys, models):
    config = tmp_path / "pengaturan.ini"
    config.write_text("[deteksi]\nmodel = akurat\n", encoding="utf-8")
    monkeypatch.setattr(pasang, "install_mediamtx", lambda data_dir: data_dir / "mediamtx.exe")
    monkeypatch.setattr(pasang, "read_version", lambda executable: "v1.22.1")
    monkeypatch.setattr(pasang, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(pasang, "find_ffprobe", lambda: "ffprobe")
    assert cli.main(["pasang", "--pengaturan", str(config)]) == 0
    assert models == ["ringan", "akurat"]
    assert "Model deteksi akurat siap." in capsys.readouterr().out


def test_unduhan_model_yang_gagal_menghentikan_pasang_dengan_pesan_jelas(monkeypatch, tmp_path, capsys):
    def fail(data_dir, key):
        raise KitError("Gagal mengunduh model deteksi (putus). Periksa sambungan internet. Jalankan lagi: python -m cctvai pasang")

    monkeypatch.setattr(pasang, "install_mediamtx", lambda data_dir: data_dir / "mediamtx.exe")
    monkeypatch.setattr(pasang, "read_version", lambda executable: "v1.22.1")
    monkeypatch.setattr(pasang, "install_model", fail)
    assert cli.main(["pasang", "--folder-data", str(tmp_path), "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 2
    assert "Gagal mengunduh model deteksi" in capsys.readouterr().err
