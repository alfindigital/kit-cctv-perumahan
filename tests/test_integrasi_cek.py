"""Tes ujung ke ujung untuk cek: kamera tiruan sungguhan dengan kata sandi berkarakter khusus."""
from __future__ import annotations

import pytest

from cctvai.checker import Candidate, check_camera, format_report, save_camera
from cctvai.config import load_config
from cctvai.probe import probe
from helpers import CameraRig

pytestmark = pytest.mark.integrasi

PASSWORD = "p@ss#w&1"


def no_onvif(ip, user=None, password=None, **options):
    return None


def test_cek_menemukan_kamera_tiruan_lalu_menyimpannya(tools_ready, tmp_path):
    data_dir = tmp_path / "data uji \u00e9"
    rig = CameraRig(data_dir, password=PASSWORD)
    try:
        rig.start_camera()
        candidates = [Candidate("Tiruan", rig.sim_port, "/utama", "/kecil")]
        result = check_camera("127.0.0.1", "admin", PASSWORD, candidates=candidates, onvif_fn=no_onvif)
        assert (result.main.info.video_codec, result.main.info.width, result.main.info.height) == ("h264", 1280, 720)
        assert (result.small.info.width, result.small.info.height) == (640, 360)
        report = format_report(result)
        assert PASSWORD not in report and "p%40ss" not in report

        wrong = check_camera("127.0.0.1", "admin", "sandi-keliru", candidates=candidates, onvif_fn=no_onvif)
        assert wrong.auth_failed and wrong.main is None and len(wrong.attempts) == 1

        path = data_dir / "pengaturan.ini"
        save_camera(path, result, "depan", "Kamera Depan", PASSWORD)
        camera = load_config(path, environ={}).cameras[0]
        # Alamat yang ditulis ke berkas (kata sandi berkode persen) benar-benar bisa dipakai FFmpeg.
        assert probe(camera.rtsp_main, 10.0).width == 1280
        assert probe(camera.rtsp_small, 10.0).width == 640
    finally:
        rig.close()
