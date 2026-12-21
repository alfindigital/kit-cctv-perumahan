from __future__ import annotations

import io
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from cctvai import recap_video
from cctvai.errors import KitError
from cctvai.recap_plan import Highlight
from cctvai.recap_video import (
    MIN_PART_SECONDS,
    OUT_FPS,
    OUT_HEIGHT,
    OUT_WIDTH,
    Piece,
    build_concat_command,
    build_piece_command,
    plan_pieces,
    purge_old,
    render_label,
)
from cctvai.store import Store

NAMES = {"depan": "Kamera Depan", "garasi": "Garasi"}
T0 = datetime(2026, 12, 18, 10, 0, 0)


def make_store(tmp_path) -> Store:
    return Store(tmp_path / "data" / "cctvai.db")


def add_clip(store, tmp_path, camera="depan", start=T0, duration=60.0, name=None, write=True):
    path = tmp_path / "klip" / camera / (name or f"{start:%Y%m%d-%H%M%S}.mp4")
    path.parent.mkdir(parents=True, exist_ok=True)
    if write:
        path.write_bytes(b"x" * 100)
    return store.add_clip(camera, path, start, duration, 100)


def light(start, seconds=5.0, camera="depan", event_id=1):
    return Highlight(event_id, camera, "orang", start, seconds, False, 0.9)


def test_potongan_memakai_klip_dan_offset(tmp_path):
    store = make_store(tmp_path)
    clip = add_clip(store, tmp_path)
    pieces = plan_pieces(store, [light(T0 + timedelta(seconds=20))], NAMES)
    assert len(pieces) == 1
    assert pieces[0].clip_path == clip.path
    assert pieces[0].offset == pytest.approx(20.0)
    assert pieces[0].seconds == pytest.approx(5.0)
    assert pieces[0].label == "Kamera Depan | 18 Des 2026 10:00:20"
    store.close()


def test_potongan_dipotong_di_akhir_klip(tmp_path):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    pieces = plan_pieces(store, [light(T0 + timedelta(seconds=56), 6.0)], NAMES)
    assert pieces[0].seconds == pytest.approx(4.0)
    store.close()


def test_potongan_lebih_pendek_dari_batas_dilewati(tmp_path):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    assert MIN_PART_SECONDS == 2.0
    assert plan_pieces(store, [light(T0 + timedelta(seconds=59), 6.0)], NAMES) == []
    assert len(plan_pieces(store, [light(T0 + timedelta(seconds=58), 6.0)], NAMES)) == 1
    store.close()


def test_klip_hilang_berkasnya_dilewati_dan_dicatat(tmp_path, caplog):
    store = make_store(tmp_path)
    add_clip(store, tmp_path, write=False)
    with caplog.at_level("WARNING"):
        assert plan_pieces(store, [light(T0 + timedelta(seconds=5))], NAMES) == []
    assert "Klip" in caplog.text
    store.close()


def test_klip_rusak_dan_terhapus_tidak_dipakai(tmp_path):
    store = make_store(tmp_path)
    broken = add_clip(store, tmp_path, start=T0)
    store.mark_broken(broken.id, "rusak")
    gone = add_clip(store, tmp_path, start=T0 + timedelta(minutes=5))
    store.mark_deleted(gone.id, T0)
    highlights = [light(T0 + timedelta(seconds=10)), light(T0 + timedelta(minutes=5, seconds=10), event_id=2)]
    assert plan_pieces(store, highlights, NAMES) == []
    store.close()


def test_klip_tanpa_lama_memakai_durasi_bawaan(tmp_path):
    store = make_store(tmp_path)
    add_clip(store, tmp_path, duration=None)
    pieces = plan_pieces(store, [light(T0 + timedelta(seconds=30), 5.0)], NAMES)
    assert len(pieces) == 1
    assert pieces[0].seconds == pytest.approx(5.0)
    assert plan_pieces(store, [light(T0 + timedelta(seconds=100), 5.0)], NAMES) == []
    store.close()


def test_sorotan_pada_klip_kamera_yang_benar(tmp_path):
    store = make_store(tmp_path)
    add_clip(store, tmp_path, camera="depan")
    other = add_clip(store, tmp_path, camera="garasi")
    pieces = plan_pieces(store, [light(T0 + timedelta(seconds=5), camera="garasi")], NAMES)
    assert [piece.clip_path for piece in pieces] == [other.path]
    assert pieces[0].label.startswith("Garasi | ")
    store.close()


def test_nama_kamera_tak_dikenal_memakai_kunci(tmp_path):
    store = make_store(tmp_path)
    add_clip(store, tmp_path, camera="gudang")
    pieces = plan_pieces(store, [light(T0 + timedelta(seconds=5), camera="gudang")], NAMES)
    assert pieces[0].label.startswith("gudang | ")
    store.close()


def test_label_png_terbaca_pillow():
    data = render_label("Kamera Depan | 18 Des 2026 10:00:20")
    image = Image.open(io.BytesIO(data))
    assert image.format == "PNG"
    assert image.width > 100 and image.height > 10


def test_perintah_potongan(tmp_path):
    piece = Piece(Path("klip.mp4"), 20.0, 5.0, "x")
    command = build_piece_command("ffmpeg", piece, Path("label.png"), Path("out.mp4"))
    assert command[0] == "ffmpeg"
    assert command[command.index("-ss") + 1] == "20.0"
    assert command[command.index("-t") + 1] == "5.0"
    assert command.index("-ss") < command.index("-i")
    inputs = [command[i + 1] for i, item in enumerate(command) if item == "-i"]
    assert inputs == ["klip.mp4", "label.png"]
    graph = command[command.index("-filter_complex") + 1]
    assert f"scale={OUT_WIDTH}:{OUT_HEIGHT}" in graph
    assert "force_original_aspect_ratio=decrease" in graph
    assert "pad=" in graph and "overlay" in graph
    assert f"fps={OUT_FPS}" in graph
    assert "-an" in command
    for pair in (("-c:v", "libx264"), ("-preset", "veryfast"), ("-crf", "28"), ("-pix_fmt", "yuv420p")):
        assert command[command.index(pair[0]) + 1] == pair[1]
    assert command[-1] == "out.mp4"
    assert not any(ord(ch) > 127 for ch in " ".join(command))


def test_perintah_gabung(tmp_path):
    command = build_concat_command("ffmpeg", Path("daftar.txt"), Path("rekap.mp4"))
    assert command[command.index("-f") + 1] == "concat"
    assert command[command.index("-safe") + 1] == "0"
    assert command[command.index("-i") + 1] == "daftar.txt"
    assert command[command.index("-c") + 1] == "copy"
    assert command[command.index("-movflags") + 1] == "+faststart"
    assert command[-1] == "rekap.mp4"


def test_bersihkan_hanya_rekap_lebih_tua_dari_tujuh_hari(tmp_path):
    now = datetime(2026, 12, 19, 22, 0, 0)

    def make_file(name, age_days):
        path = tmp_path / name
        path.write_bytes(b"x")
        stamp = (now - timedelta(days=age_days)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    old = make_file("rekap-20261201-220000.mp4", 18)
    edge = make_file("rekap-20261213-220000.mp4", 6)
    other = make_file("catatan.mp4", 30)
    text = make_file("rekap-lama.txt", 30)
    assert purge_old(tmp_path, now) == 1
    assert not old.exists()
    assert edge.exists() and other.exists() and text.exists()


def test_bersihkan_folder_tak_ada(tmp_path):
    assert purge_old(tmp_path / "tidak-ada", datetime(2026, 12, 19)) == 0


def test_tanpa_potongan_hasilnya_none(tmp_path):
    store = make_store(tmp_path)
    out = tmp_path / "rekap"
    assert recap_video.build_recap_video(store, [], NAMES, out, T0, ffmpeg="ffmpeg-palsu") is None
    store.close()


class FakeRun:
    def __init__(self, returncode=0, stderr=""):
        self.returncode, self.stderr, self.calls = returncode, stderr, []

    def __call__(self, command, **options):
        self.calls.append(command)
        class Result:
            pass
        result = Result()
        result.returncode, result.stderr, result.stdout = self.returncode, self.stderr, ""
        return result


def test_ffmpeg_gagal_berpesan_awam_dan_folder_kerja_hilang(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    runner = FakeRun(1, "Error: sesuatu rusak")
    monkeypatch.setattr(recap_video.subprocess, "run", runner)
    out = tmp_path / "rekap"
    with pytest.raises(KitError) as info:
        recap_video.build_recap_video(store, [light(T0 + timedelta(seconds=5))], NAMES, out, T0, ffmpeg="ffmpeg-palsu")
    assert "FFmpeg" in str(info.value)
    assert list(out.iterdir()) == []
    store.close()


def test_tanpa_libx264_pesan_khusus(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    runner = FakeRun(1, "Unknown encoder 'libx264'\nError selecting an encoder")
    monkeypatch.setattr(recap_video.subprocess, "run", runner)
    out = tmp_path / "rekap"
    with pytest.raises(KitError) as info:
        recap_video.build_recap_video(store, [light(T0 + timedelta(seconds=5))], NAMES, out, T0, ffmpeg="ffmpeg-palsu")
    assert "gyan.dev" in str(info.value)
    assert list(out.iterdir()) == []
    store.close()


def test_batas_waktu_ffmpeg_tiga_ratus_detik(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    seen = []

    def run(command, **options):
        seen.append(options.get("timeout"))
        raise recap_video.subprocess.TimeoutExpired(command, options.get("timeout"))

    monkeypatch.setattr(recap_video.subprocess, "run", run)
    with pytest.raises(KitError):
        recap_video.build_recap_video(
            store, [light(T0 + timedelta(seconds=5))], NAMES, tmp_path / "rekap", T0, ffmpeg="ffmpeg-palsu"
        )
    assert seen == [300]
    assert list((tmp_path / "rekap").iterdir()) == []
    store.close()


def test_ffmpeg_tidak_ada_berpesan_awam(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_clip(store, tmp_path)
    monkeypatch.setattr(recap_video, "find_ffmpeg", lambda: (_ for _ in ()).throw(KitError("FFmpeg belum terpasang")))
    with pytest.raises(KitError, match="FFmpeg"):
        recap_video.build_recap_video(store, [light(T0 + timedelta(seconds=5))], NAMES, tmp_path / "rekap", T0)
    store.close()
