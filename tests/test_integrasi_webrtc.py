"""Tes integrasi WebRTC: hub sungguhan menjawab permintaan tayangan (WHEP) seperti dari browser."""
from __future__ import annotations

import re
import time

import httpx
import pytest

from cctvai.hub import local_url, wait_stream, whep_url
from cctvai.probe import ProbeError, probe
from cctvai.webstream import WebStreams
from helpers import CameraRig, whep_offer

pytestmark = pytest.mark.integrasi
CANDIDATE = re.compile(r"^a=candidate:\S+ \d+ \S+ \d+ (\S+) (\d+) typ \S+", re.MULTILINE)


def wait_path(streams: WebStreams, key: str, timeout: float = 40.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        path = streams.path_for(key)
        if path:
            return path
        time.sleep(0.2)
    raise AssertionError(f"Jalur tayangan untuk {key} belum ditentukan setelah {timeout:g} detik")


def ask_whep(rig: CameraRig, path: str) -> httpx.Response:
    with httpx.Client(trust_env=False, timeout=15.0) as client:
        return client.post(
            whep_url(path, rig.webrtc.http_port), content=whep_offer(), headers={"Content-Type": "application/sdp"}
        )


def test_kamera_h264_tayang_langsung_dan_hanya_untuk_komputer_ini(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", webrtc=True) as rig:
        streams = WebStreams([rig.camera], hub_port=rig.hub_port, retry_seconds=1.0)
        streams.start()
        try:
            path = wait_path(streams, "depan")
            answer = ask_whep(rig, path)
        finally:
            streams.stop()
    assert path == "depan-kecil"
    assert answer.status_code == 201
    assert answer.headers["content-type"].startswith("application/sdp")
    assert "m=video" in answer.text
    assert "H264/90000" in answer.text
    found = CANDIDATE.findall(answer.text)
    assert found
    assert all(address == "127.0.0.1" and port == str(rig.webrtc.udp_port) for address, port in found)


def test_kamera_h265_tayang_lewat_jalur_web_h264_yang_ikut_berhenti(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", codec="h265", webrtc=True) as rig:
        streams = WebStreams([rig.camera], hub_port=rig.hub_port, retry_seconds=1.0)
        streams.start()
        web_url = local_url("depan-web", port=rig.hub_port)
        try:
            path = wait_path(streams, "depan")
            info = wait_stream(web_url, 30.0)
            answer = ask_whep(rig, path)
        finally:
            streams.stop()
        with pytest.raises(ProbeError):
            probe(web_url, 3.0)
    assert path == "depan-web"
    assert info.video_codec == "h264"
    assert not info.has_b_frames
    assert answer.status_code == 201
    assert "H264/90000" in answer.text


def test_siaran_bersuara_tetap_tayang_gambarnya(tools_ready, tmp_path):
    with CameraRig(tmp_path / "data", audio=True, webrtc=True) as rig:
        streams = WebStreams([rig.camera], hub_port=rig.hub_port, retry_seconds=1.0)
        streams.start()
        try:
            path = wait_path(streams, "depan")
            answer = ask_whep(rig, path)
        finally:
            streams.stop()
    assert path == "depan-kecil"
    assert answer.status_code == 201
    assert "m=video" in answer.text
    assert "H264/90000" in answer.text
