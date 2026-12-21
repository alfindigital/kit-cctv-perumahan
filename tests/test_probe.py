from __future__ import annotations

import json
import os
import subprocess
import types

import pytest

from cctvai.probe import ProbeError, build_probe_command, classify_error, describe, parse_probe_output, probe

SAMPLE = json.dumps(
    {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "codec_tag_string": "avc1",
                "width": 1280,
                "height": 720,
                "has_b_frames": 0,
                "avg_frame_rate": "15/1",
                "r_frame_rate": "15/1",
            },
            {"codec_type": "audio", "codec_name": "pcm_alaw"},
        ],
        "format": {"duration": "6.000000"},
    }
)
# Pesan asli ffprobe 8.1.1 di Windows (uji 17 Des 2026).
AUTH = (
    "[rtsp @ 0000024334336dc0] method DESCRIBE failed: 401 (Unauthorized)\n"
    "rtsp://admin:salah@127.0.0.1:19554/utama: Server returned 401 Unauthorized (authorization failed)"
)
MISSING = (
    "[rtsp @ 000001bfe97b3c40] method DESCRIBE failed: 404 (Not Found)\n"
    "rtsp://127.0.0.1:18554/depan: Server returned 404 Not Found"
)
REFUSED = (
    "[tcp @ 0000024dc6401f00] Connection to tcp://127.0.0.1:19554?timeout=5000000 failed: Error number -138 occurred\n"
    "rtsp://127.0.0.1:19554/utama: Error number -138 occurred"
)


def runner(returncode=0, stdout="", stderr=""):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return run, calls


def test_jawaban_ffprobe_diurai():
    info = parse_probe_output(SAMPLE)
    assert (info.video_codec, info.width, info.height, info.fps) == ("h264", 1280, 720, 15.0)
    assert info.has_b_frames is False
    assert info.audio_codec == "pcm_alaw"
    assert info.duration == 6.0
    assert info.video_tag == "avc1"


def test_laju_gambar_cadangan_dan_tanpa_suara():
    data = json.loads(SAMPLE)
    data["streams"] = [dict(data["streams"][0], codec_name="hevc", codec_tag_string="hvc1", avg_frame_rate="0/0", r_frame_rate="25/1", has_b_frames=2)]
    data["format"] = {"duration": "N/A"}
    info = parse_probe_output(json.dumps(data))
    assert (info.video_codec, info.video_tag, info.fps) == ("hevc", "hvc1", 25.0)
    assert info.has_b_frames is True
    assert info.audio_codec is None
    assert info.duration is None


def test_tanpa_gambar_dianggap_tidak_sah():
    with pytest.raises(ProbeError) as caught:
        parse_probe_output(json.dumps({"streams": [{"codec_type": "audio", "codec_name": "aac"}], "format": {}}))
    assert caught.value.reason == "invalid"


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (AUTH, "auth"),
        (MISSING, "not_found"),
        (REFUSED, "unreachable"),
        (REFUSED.replace("19554", "8401").replace("-138", "-10060"), "unreachable"),
        ("rtsp://kamera/x: Server returned 403 Forbidden (access denied)", "auth"),
        ("rtsp://kamera/x: Failed to resolve hostname kamera: No such host is known.", "unreachable"),
        ("klip.mp4: Invalid data found when processing input", "invalid"),
        ("", "invalid"),
    ],
)
def test_galat_digolongkan(stderr, reason):
    assert classify_error(stderr) == reason


def test_perintah_untuk_rtsp_dan_untuk_berkas():
    rtsp = build_probe_command("ffprobe", "rtsp://127.0.0.1:8554/depan", 8.0)
    assert rtsp[:7] == ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "8000000"]
    assert rtsp[-1] == "rtsp://127.0.0.1:8554/depan"
    berkas = build_probe_command("ffprobe", "C:/data uji/klip.mp4", 8.0)
    assert "-rtsp_transport" not in berkas and berkas[-1] == "C:/data uji/klip.mp4"
    assert berkas[-5:-1] == ["-show_streams", "-show_format", "-of", "json"]


def test_probe_berhasil():
    run, calls = runner(stdout=SAMPLE)
    info = probe("rtsp://127.0.0.1:8554/depan", 8.0, ffprobe="ffprobe", run=run)
    assert info.width == 1280
    assert calls[0][1]["timeout"] == 13.0


def test_pemeriksaan_berkas_klip_kebal_ctrl_c():
    """Ctrl+C di jendela tidak boleh mematikan ffprobe yang sedang memeriksa klip, supaya klip sehat tidak dicap rusak."""
    run, calls = runner(stdout=SAMPLE)
    probe("C:/data uji/klip.mp4", ffprobe="ffprobe", run=run)
    probe("rtsp://127.0.0.1:8554/depan", ffprobe="ffprobe", run=run)
    shield = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    assert [kwargs["creationflags"] for _, kwargs in calls] == [shield, 0]


def test_probe_gagal_memberi_pesan_awam_tanpa_kata_sandi():
    run, _ = runner(returncode=1, stderr=AUTH)
    with pytest.raises(ProbeError) as caught:
        probe("rtsp://admin:salah@127.0.0.1:19554/utama", ffprobe="ffprobe", run=run)
    assert caught.value.reason == "auth"
    assert "kata sandi" in str(caught.value)
    assert "salah" not in str(caught.value) and "salah" not in caught.value.detail


def test_probe_terlalu_lama():
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with pytest.raises(ProbeError) as caught:
        probe("rtsp://127.0.0.1:8554/depan", ffprobe="ffprobe", run=run)
    assert caught.value.reason == "timeout"


def test_jawaban_bukan_json_dianggap_tidak_sah():
    run, _ = runner(stdout="bukan json")
    with pytest.raises(ProbeError) as caught:
        probe("klip.mp4", ffprobe="ffprobe", run=run)
    assert caught.value.reason == "invalid"


def test_ringkasan_untuk_manusia():
    assert describe(parse_probe_output(SAMPLE)) == "H.264 1280x720 15 fps, suara G.711"
    data = json.loads(SAMPLE)
    data["streams"] = [dict(data["streams"][0], codec_name="hevc")]
    assert describe(parse_probe_output(json.dumps(data))) == "H.265 1280x720 15 fps, tanpa suara"
