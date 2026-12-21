"""Alat bantu kecil untuk tes."""
from __future__ import annotations

import socket
import struct
import subprocess
import time
from pathlib import Path


def fake_token() -> str:
    """Token bot palsu berbentuk benar. Dirakit saat jalan supaya tidak ada token utuh tertulis di berkas."""
    return "123456789:" + "A" * 35


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def whep_offer() -> str:
    """Tawaran SDP seperti dari browser yang hanya ingin menerima video H.264, untuk menguji WebRTC tanpa browser."""
    fingerprint = ":".join(["AB"] * 32)
    lines = [
        "v=0",
        "o=- 4611731400430051336 2 IN IP4 127.0.0.1",
        "s=-",
        "t=0 0",
        "a=group:BUNDLE 0",
        "a=msid-semantic: WMS",
        "m=video 9 UDP/TLS/RTP/SAVPF 96",
        "c=IN IP4 0.0.0.0",
        "a=rtcp:9 IN IP4 0.0.0.0",
        "a=ice-ufrag:uji1",
        "a=ice-pwd:ujiujiujiujiujiujiujiuji",
        "a=ice-options:trickle",
        f"a=fingerprint:sha-256 {fingerprint}",
        "a=setup:actpass",
        "a=mid:0",
        "a=recvonly",
        "a=rtcp-mux",
        "a=rtpmap:96 H264/90000",
        "a=rtcp-fb:96 nack",
        "a=rtcp-fb:96 nack pli",
        "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
        "",
    ]
    return "\r\n".join(lines)


def atom_order(path: Path) -> list[str]:
    """Urutan atom tingkat atas sebuah berkas MP4, misalnya ['ftyp', 'moov', 'free', 'mdat']."""
    names = []
    with open(path, "rb") as handle:
        while True:
            head = handle.read(8)
            if len(head) < 8:
                break
            size, kind = struct.unpack(">I4s", head)
            skip = size - 8
            if size == 1:
                size = struct.unpack(">Q", handle.read(8))[0]
                skip = size - 16
            names.append(kind.decode("latin1"))
            if size == 0:
                break
            handle.seek(skip, 1)
    return names


class AppClient:
    """Memanggil aplikasi web langsung, tanpa server dan tanpa port, seperti browser yang membuka base_url."""

    def __init__(self, app, base_url: str = "http://127.0.0.1:8080") -> None:
        self.app = app
        self.base_url = base_url

    def request(self, method: str, url: str, **options):
        import asyncio

        import httpx

        async def call():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=self.base_url) as client:
                return await client.request(method, url, **options)

        return asyncio.run(call())

    def get(self, url: str, **options):
        return self.request("GET", url, **options)

    def post(self, url: str, **options):
        return self.request("POST", url, **options)


def kit_config(data_dir: Path, cameras=None, detect=None, dashboard=None):
    """Pengaturan siap pakai untuk tes: satu kamera bernama depan bila kameranya tidak disebut."""
    from cctvai.config import CameraConfig, Config, DashboardConfig, DetectConfig, RecordConfig, TelegramConfig

    if cameras is None:
        cameras = (CameraConfig(key="depan", name="Kamera Depan", rtsp_main="rtsp://192.168.1.50:8554/utama"),)
    return Config(
        path=data_dir.parent / "pengaturan.ini",
        data_dir=data_dir,
        telegram=TelegramConfig(fake_token(), None, None, None, None),
        cameras=tuple(cameras),
        record=RecordConfig(),
        later={},
        detect=detect or DetectConfig(),
        dashboard=dashboard or DashboardConfig(),
    )


def video_frames(video: Path, fps: float, start: float = 0.0, seconds: float | None = None) -> list:
    """Gambar dari berkas video (640x360, merah-hijau-biru), diambil fps gambar per detik mulai detik start."""
    import numpy as np

    from cctvai.tools import find_ffmpeg

    width, height = 640, 360
    command = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(start)]
    if seconds is not None:
        command += ["-t", str(seconds)]
    command += ["-i", str(video), "-vf", f"fps={fps},scale={width}:{height}", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    raw = subprocess.run(command, capture_output=True, check=True, timeout=120).stdout
    size = width * height * 3
    return [
        np.frombuffer(raw[offset : offset + size], dtype=np.uint8).reshape(height, width, 3)
        for offset in range(0, len(raw) - size + 1, size)
    ]


class CameraRig:
    """Kamera tiruan + hub sungguhan untuk tes integrasi. Port dipilih acak supaya tidak bentrok dengan kit yang sedang jalan."""

    def __init__(
        self,
        data_dir: Path,
        codec: str = "h264",
        audio: bool = False,
        password: str | None = None,
        video: Path | None = None,
        webrtc: bool = False,
    ) -> None:
        from cctvai.config import CameraConfig
        from cctvai.hub import WebrtcOptions
        from cctvai.simulator import stream_urls

        self.data_dir = data_dir
        self.codec = codec
        self.audio = audio
        self.password = password
        self.video = video
        self.user = "admin" if password else None
        ports: list[int] = []
        while len(ports) < 3:
            port = free_port()
            if port not in ports:
                ports.append(port)
        self.sim_port, self.hub_port, web_port = ports
        # WebRTC hanya dinyalakan bila tesnya memerlukan; tanpa itu hub sama persis dengan tahap 1.
        self.webrtc = WebrtcOptions(http_port=web_port, udp_port=free_udp_port()) if webrtc else None
        main_url, small_url = stream_urls(self.sim_port, self.user, password)
        self.camera = CameraConfig(key="depan", name="Kamera Depan", rtsp_main=main_url, rtsp_small=small_url)
        self.hub = None
        self._camera_processes: list = []

    def start_camera(self) -> None:
        from cctvai.hub import port_open, wait_stream
        from cctvai.simulator import start_simulator

        deadline = time.monotonic() + 10
        while port_open(self.sim_port) and time.monotonic() < deadline:
            time.sleep(0.2)
        self._camera_processes = list(
            start_simulator(
                self.data_dir,
                port=self.sim_port,
                codec=self.codec,
                audio=self.audio,
                read_user=self.user,
                read_password=self.password,
                video=self.video,
            )
        )
        wait_stream(self.camera.rtsp_main, 40.0)

    def stop_camera(self) -> None:
        for process in reversed(self._camera_processes):
            process.stop()
        self._camera_processes = []

    def start_hub(self) -> None:
        from cctvai.hub import start_hub

        self.hub = start_hub(self.data_dir, [self.camera], port=self.hub_port, webrtc=self.webrtc)

    def close(self) -> None:
        if self.hub is not None:
            self.hub.stop()
            self.hub = None
        self.stop_camera()

    def __enter__(self) -> "CameraRig":
        try:
            self.start_camera()
            self.start_hub()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
