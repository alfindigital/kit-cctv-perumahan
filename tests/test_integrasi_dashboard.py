"""Dashboard sungguhan: kamera tiruan, hub dengan WebRTC, model deteksi, dan server web di port acak."""
from __future__ import annotations

import io
import re
import shutil
import threading
import time

import httpx
import pytest
from PIL import Image

from cctvai.config import DashboardConfig
from cctvai.dashboard import run_dashboard
from cctvai.hub import port_open
from cctvai.models import model_path
from cctvai.simulator import SAMPLE_VIDEO
from helpers import CameraRig, free_port, kit_config, whep_offer

pytestmark = pytest.mark.integrasi

CANDIDATE = re.compile(r"^a=candidate:\S+ \d+ \S+ \d+ (\S+) (\d+) typ \S+", re.MULTILINE)
SDP = {"X-Cctvai": "1", "Content-Type": "application/sdp"}


class RunningDashboard:
    """run_dashboard di utas sendiri, seperti perintah dashboard, dengan klien HTTP biasa ke portnya."""

    def __init__(self, config, rig: CameraRig) -> None:
        self.port = config.dashboard.port
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(config, rig), daemon=True)
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False, timeout=15.0)

    def _run(self, config, rig: CameraRig) -> None:
        try:
            run_dashboard(config, self.stop, hub_port=rig.hub_port, webrtc=rig.webrtc)
        except BaseException as exc:
            self.error = exc

    def __enter__(self) -> "RunningDashboard":
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop.set()
        self.thread.join(timeout=60)
        self.client.close()

    def wait_status(self, check, timeout: float = 90.0) -> dict:
        """Tunggu sampai /api/status memenuhi check. Gagal bila dashboard berhenti atau waktunya habis."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            assert self.error is None, f"Dashboard berhenti dengan galat: {self.error!r}"
            try:
                reply = self.client.get("/api/status")
            except httpx.TransportError:
                reply = None
            if reply is not None and reply.status_code == 200:
                last = reply.json()
                if check(last):
                    return last
            time.sleep(0.5)
        raise AssertionError(f"Keadaan dashboard tidak tercapai dalam {timeout} detik. Terakhir: {last}")


def eventually(action, accept, timeout: float = 30.0):
    """Ulangi action sampai hasilnya diterima accept atau waktunya habis. Hasil terakhir dikembalikan."""
    deadline = time.monotonic() + timeout
    while True:
        result = action()
        if accept(result) or time.monotonic() >= deadline:
            return result
        time.sleep(0.5)


def ask_live(running: RunningDashboard) -> httpx.Response:
    # Jalur tayangan bisa diumumkan sesaat sebelum gambarnya tersedia; browser juga mencoba lagi bila dijawab 503.
    return eventually(
        lambda: running.client.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP),
        lambda reply: reply.status_code != 503,
    )


def check_answer(reply: httpx.Response, udp_port: int) -> None:
    assert reply.status_code == 201, reply.text
    assert reply.headers["content-type"].startswith("application/sdp")
    assert "location" not in reply.headers
    assert "m=video" in reply.text and "H264/90000" in reply.text
    candidates = CANDIDATE.findall(reply.text)
    assert candidates and all(candidate == ("127.0.0.1", str(udp_port)) for candidate in candidates)


def install_model(data_dir, model_ready) -> None:
    target = model_path(data_dir, "ringan")
    target.parent.mkdir(parents=True)
    shutil.copyfile(model_path(model_ready, "ringan"), target)


def test_dashboard_menayangkan_menandai_dan_mencatat_kejadian(tools_ready, model_ready, tmp_path):
    rig = CameraRig(tmp_path / "data", video=SAMPLE_VIDEO, webrtc=True)
    config = kit_config(rig.data_dir, cameras=(rig.camera,), dashboard=DashboardConfig(port=free_port()))
    install_model(config.data_dir, model_ready)
    try:
        rig.start_camera()
        with RunningDashboard(config, rig) as running:
            status = running.wait_status(lambda data: data["cameras"][0]["live"] and data["cameras"][0]["online"])
            assert status["detection"] == {"running": True, "problem": None}
            page = running.client.get("/")
            assert page.status_code == 200 and "CCTV AI Kit" in page.text
            check_answer(ask_live(running), rig.webrtc.udp_port)

            image = eventually(
                lambda: running.client.get("/api/cameras/depan/ai-image"), lambda reply: reply.status_code != 404
            )
            assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
            with Image.open(io.BytesIO(image.content)) as marked:
                assert marked.format == "JPEG" and marked.size == (640, 360)

            # Video contoh berisi orang, mobil, dan motor: kejadian pertama muncul beserta fotonya.
            deadline = time.monotonic() + 90
            events = []
            while time.monotonic() < deadline and not any(item["photo"] for item in events):
                events = running.client.get("/api/events").json()["events"]
                time.sleep(1.0)
            shown = next(item for item in events if item["photo"])
            assert shown["camera_name"] == "Kamera Depan" and shown["label"] in {"orang", "mobil", "motor"}
            photo = running.client.get(shown["photo"])
            assert photo.status_code == 200 and photo.content[:2] == b"\xff\xd8"

            assert running.client.post("/api/cameras/depan/stop").status_code == 403
            assert running.client.get("/api/status", headers={"Host": "evil.example"}).status_code == 400
        assert running.error is None
        assert not running.thread.is_alive()
        assert not port_open(config.dashboard.port)
    finally:
        rig.close()


def test_tanpa_model_deteksi_mati_tetapi_tayangan_h265_tetap_jalan(tools_ready, tmp_path):
    rig = CameraRig(tmp_path / "data", codec="h265", webrtc=True)
    config = kit_config(rig.data_dir, cameras=(rig.camera,), dashboard=DashboardConfig(port=free_port()))
    try:
        rig.start_camera()
        with RunningDashboard(config, rig) as running:
            status = running.wait_status(lambda data: data["cameras"][0]["live"])
            assert status["detection"]["running"] is False
            assert "python -m cctvai pasang" in status["detection"]["problem"]
            assert status["cameras"][0]["online"] is None
            # Kamera H.265 ditonton lewat jalur yang sudah diubah FFmpeg ke H.264.
            check_answer(ask_live(running), rig.webrtc.udp_port)
            assert running.client.get("/api/cameras/depan/ai-image").status_code == 404
        assert running.error is None
        assert not running.thread.is_alive()
    finally:
        rig.close()
