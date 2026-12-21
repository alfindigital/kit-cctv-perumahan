from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import pytest

from cctvai import recorder
from cctvai.config import CameraConfig, RecordConfig
from cctvai.errors import KitError
from cctvai.probe import ProbeError, StreamInfo, probe
from cctvai.recorder import build_record_command, clips_dir, parse_clip_start, scan_completed, start_recorder
from cctvai.store import BROKEN, NEW, SENT, Store
from helpers import CameraRig, atom_order

H264 = StreamInfo("h264", 1280, 720, 15.0, False, None, None, "avc1")
H265_AUDIO = StreamInfo("hevc", 1280, 720, 15.0, False, "pcm_alaw", None, "hev1")
CLIP = StreamInfo("h264", 1280, 720, 15.0, False, None, 60.0, "avc1")
SOURCE = "rtsp://127.0.0.1:8554/depan"


def make_clips(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        path = folder / name
        path.write_bytes(b"x" * 100)
        paths.append(path)
    return paths


def test_perintah_rekam_h264_tanpa_suara(tmp_path):
    command = build_record_command("ffmpeg", SOURCE, tmp_path, 60, False, H264)
    assert command[0] == "ffmpeg"
    assert command[command.index("-i") + 1] == SOURCE
    assert command[command.index("-c:v") + 1] == "copy"
    assert "-an" in command and "-tag:v" not in command
    assert command[command.index("-segment_time") + 1] == "60"
    assert command[command.index("-segment_format_options") + 1] == "movflags=+faststart"
    assert command[command.index("-strftime") + 1] == "1"
    assert command[-1] == str(tmp_path / "%Y%m%d-%H%M%S.mp4")


def test_perintah_rekam_h265_diberi_tanda_hvc1(tmp_path):
    command = build_record_command("ffmpeg", SOURCE, tmp_path, 60, False, H265_AUDIO)
    assert command[command.index("-tag:v") + 1] == "hvc1"
    assert "-an" in command


def test_suara_hanya_direkam_bila_diminta_dan_ada(tmp_path):
    with_audio = build_record_command("ffmpeg", SOURCE, tmp_path, 60, True, H265_AUDIO)
    assert with_audio[with_audio.index("-c:a") + 1] == "aac"
    assert "-an" not in with_audio
    assert "-an" in build_record_command("ffmpeg", SOURCE, tmp_path, 60, True, H264)


def test_folder_bertanda_persen_ditolak(tmp_path):
    with pytest.raises(KitError) as caught:
        build_record_command("ffmpeg", SOURCE, tmp_path / "data 100%", 60, False, H264)
    assert "persen" in str(caught.value)


def test_waktu_mulai_dari_nama_berkas():
    assert parse_clip_start(Path("20261217-080100.mp4")) == datetime(2026, 12, 17, 8, 1, 0)
    assert parse_clip_start(Path("catatan.mp4")) is None


def test_klip_terbaru_dianggap_masih_ditulis(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    folder = clips_dir(tmp_path, "depan")
    assert folder == tmp_path / "klip" / "depan"
    assert scan_completed("depan", folder, store) == []
    make_clips(folder, "20261217-080000.mp4", "20261217-080100.mp4", "20261217-080200.mp4", "lain.mp4")
    first = scan_completed("depan", folder, store, probe_fn=lambda target: CLIP)
    assert [clip.path.name for clip in first] == ["20261217-080000.mp4", "20261217-080100.mp4"]
    assert all(clip.status == NEW and clip.duration == 60.0 and clip.size_bytes == 100 for clip in first)
    assert first[0].started_at == datetime(2026, 12, 17, 8, 0, 0)
    assert scan_completed("depan", folder, store, probe_fn=lambda target: CLIP) == []
    last = scan_completed("depan", folder, store, include_newest=True, probe_fn=lambda target: CLIP)
    assert [clip.path.name for clip in last] == ["20261217-080200.mp4"]
    store.close()


def test_klip_rusak_dicatat_sebagai_rusak(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    folder = clips_dir(tmp_path, "depan")
    make_clips(folder, "20261217-080000.mp4", "20261217-080100.mp4")

    def broken(target):
        raise ProbeError("invalid", "moov atom not found")

    clips = scan_completed("depan", folder, store, probe_fn=broken)
    assert [(clip.status, clip.duration) for clip in clips] == [(BROKEN, None)]
    assert "tidak bisa dibaca" in clips[0].last_error
    assert store.pending_clips() == []
    store.close()


@pytest.mark.parametrize(
    "error", [ProbeError("timeout"), ProbeError("invalid", "20261217-080000.mp4: Permission denied")], ids=["lambat", "terkunci"]
)
def test_klip_gagal_dibaca_sesaat_tidak_dicap_rusak(tmp_path, error):
    store = Store(tmp_path / "cctvai.db")
    folder = clips_dir(tmp_path, "depan")
    make_clips(folder, "20261217-080000.mp4", "20261217-080100.mp4")
    answers = [error]

    def flaky(target):
        if answers:
            raise answers.pop()
        return CLIP

    assert scan_completed("depan", folder, store, probe_fn=flaky) == []
    assert store.counts() == {}
    again = scan_completed("depan", folder, store, probe_fn=flaky)
    assert [(clip.path.name, clip.status) for clip in again] == [("20261217-080000.mp4", NEW)]
    store.close()


def test_catatan_klip_mengikuti_folder_data_yang_dipindah(tmp_path):
    old = tmp_path / "unduhan" / "data"
    store = Store(old / "cctvai.db")
    make_clips(clips_dir(old, "depan"), "20261217-080000.mp4", "20261217-080100.mp4", "20261217-080200.mp4")
    recorded = scan_completed("depan", clips_dir(old, "depan"), store, include_newest=True, probe_fn=lambda target: CLIP)
    for clip in recorded[:2]:
        store.mark_sent(clip.id, datetime(2026, 12, 17, 9, 0, 0))
    store.close()
    new = tmp_path / "cctv" / "data"
    new.parent.mkdir()
    old.rename(new)
    store = Store(new / "cctvai.db")
    assert scan_completed("depan", clips_dir(new, "depan"), store, include_newest=True, probe_fn=lambda target: CLIP) == []
    assert store.counts() == {SENT: 2, NEW: 1}
    assert [clip.path for clip in store.pending_clips()] == [clips_dir(new, "depan") / "20261217-080200.mp4"]
    assert all(clip.path.exists() for clip in store.oldest_sent())
    store.close()


def test_perekam_menunggu_kamera_lewat_hub(monkeypatch, tmp_path):
    made = {}

    class FakeProcess:
        def __init__(self, name, command, **options):
            made.update(name=name, command=command, options=options)

        def start(self):
            made["started"] = True

    monkeypatch.setattr(recorder, "ManagedProcess", FakeProcess)
    camera = CameraConfig(key="depan", name="Kamera Depan", rtsp_main="rtsp://192.168.1.50:8554/Streaming/Channels/101")
    answers = [ProbeError("not_found"), H264]

    def fake_probe(target, timeout_s):
        assert target == "rtsp://127.0.0.1:18554/depan"
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    start_recorder(camera, RecordConfig(), tmp_path, hub_port=18554, ffmpeg="ffmpeg", probe_fn=fake_probe)
    assert made["name"] == "perekam-depan" and made["started"] is True
    assert made["options"]["quit_input"] == b"q\n"
    assert clips_dir(tmp_path, "depan").is_dir()
    with pytest.raises(KitError) as caught:
        made["command"]()
    assert "Kamera Depan" in str(caught.value)
    command = made["command"]()
    assert command[command.index("-i") + 1] == "rtsp://127.0.0.1:18554/depan"
    assert "192.168.1.50" not in " ".join(command)


@pytest.mark.integrasi
def test_rekam_dari_hub_menjadi_klip_siap_putar(tools_ready, tmp_path):
    data = tmp_path / "data uji \u00e9"
    store = Store(data / "cctvai.db")
    with CameraRig(data) as rig:
        process = start_recorder(rig.camera, RecordConfig(clip_seconds=4), data, hub_port=rig.hub_port)
        try:
            assert process.wait_running(30)
            time.sleep(13)
        finally:
            process.stop()
        clips = scan_completed("depan", clips_dir(data, "depan"), store, include_newest=True)
    store.close()
    assert process.last_exit_code == 0
    assert len(clips) >= 3
    assert all(clip.status == NEW for clip in clips)
    assert all(atom_order(clip.path)[:2] == ["ftyp", "moov"] for clip in clips)
    # Klip dipotong di gambar kunci, jadi panjangnya 4 detik ditambah paling banyak satu jarak gambar kunci (2 detik).
    assert 3.0 <= clips[0].duration <= 6.5


@pytest.mark.integrasi
def test_rekam_h265_bersuara_menjadi_hvc1_dan_aac(tools_ready, tmp_path):
    data = tmp_path / "data"
    store = Store(data / "cctvai.db")
    with CameraRig(data, codec="h265", audio=True) as rig:
        process = start_recorder(rig.camera, RecordConfig(clip_seconds=4, audio=True), data, hub_port=rig.hub_port)
        try:
            assert process.wait_running(40)
            time.sleep(11)
        finally:
            process.stop()
        clips = scan_completed("depan", clips_dir(data, "depan"), store, include_newest=True)
    store.close()
    assert len(clips) >= 2 and all(clip.status == NEW for clip in clips)
    info = probe(str(clips[0].path))
    assert (info.video_codec, info.video_tag, info.audio_codec) == ("hevc", "hvc1", "aac")
