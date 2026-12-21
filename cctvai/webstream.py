"""Jalur tayangan browser: siaran kamera apa adanya bila browser bisa memutarnya, atau salinan H.264 dari FFmpeg."""
from __future__ import annotations

import logging
import threading
from typing import Callable, Iterable, Sequence

from .config import CameraConfig
from .hub import HUB_RTSP_PORT, local_url, path_name, web_path
from .probe import ProbeError, StreamInfo, describe, probe
from .procs import ManagedProcess
from .tools import find_ffmpeg

log = logging.getLogger("cctvai.tayangan")
RETRY_SECONDS = 5.0
PROBE_SECONDS = 8.0


def needs_transcode(info: StreamInfo) -> bool:
    """Lewat WebRTC, browser hanya andal memutar H.264 tanpa B-frame. Siaran lain dibuat ulang lebih dulu."""
    return info.video_codec != "h264" or info.has_b_frames


def build_web_command(ffmpeg: str, source_url: str, target_url: str) -> list[str]:
    """Ubah siaran dari hub menjadi H.264 tanpa B-frame dan tanpa suara, lalu kirim balik ke jalur web di hub."""
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        "10000000",
        "-i",
        source_url,
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-bf",
        "0",
        "-g",
        "30",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "rtsp",
        "-rtsp_transport",
        "tcp",
        target_url,
    ]


def _managed(name: str, command: Sequence[str]) -> ManagedProcess:
    return ManagedProcess(name, command, quit_input=b"q\n")


class WebStreams:
    """Menentukan jalur yang ditonton browser untuk tiap kamera, dan menjalankan FFmpeg pengubah bila perlu.

    Jenis siaran baru diketahui setelah kamera mengirim gambar, jadi pemeriksaannya diulang di latar sampai berhasil.
    """

    def __init__(
        self,
        cameras: Iterable[CameraConfig],
        hub_port: int = HUB_RTSP_PORT,
        ffmpeg: str | None = None,
        probe_fn: Callable[..., StreamInfo] = probe,
        process_factory: Callable[[str, Sequence[str]], ManagedProcess] = _managed,
        retry_seconds: float = RETRY_SECONDS,
    ) -> None:
        self._cameras = {camera.key: camera for camera in cameras}
        self._hub_port = hub_port
        self._ffmpeg = ffmpeg
        self._probe = probe_fn
        self._factory = process_factory
        self._retry_seconds = retry_seconds
        self._paths: dict[str, str] = {}
        self._processes: list[ManagedProcess] = []
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None

    def path_for(self, camera_key: str) -> str | None:
        """Nama jalur di hub untuk browser, atau None bila kamera itu belum mengirim gambar sejak program menyala."""
        with self._lock:
            return self._paths.get(camera_key)

    def start(self) -> None:
        if self._ffmpeg is None:
            self._ffmpeg = find_ffmpeg()
        self._halt.clear()
        self._thread = threading.Thread(target=self._work, name="tayangan-web", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        if self._thread is not None:
            self._thread.join(PROBE_SECONDS + 10)
            self._thread = None
        with self._lock:
            processes, self._processes = self._processes, []
        for process in processes:
            process.stop()

    def check_once(self) -> None:
        """Periksa sekali setiap kamera yang jalurnya belum ditentukan."""
        for camera in self._cameras.values():
            if self._halt.is_set():
                return
            if self.path_for(camera.key) is None:
                self._decide(camera)

    def _decide(self, camera: CameraConfig) -> None:
        source = path_name(camera.key, small=bool(camera.rtsp_small))
        source_url = local_url(source, port=self._hub_port)
        try:
            info = self._probe(source_url, PROBE_SECONDS)
        except ProbeError:
            return
        with self._lock:
            if self._halt.is_set():
                return
            if not needs_transcode(info):
                self._paths[camera.key] = source
                return
            target = web_path(camera.key)
            command = build_web_command(self._ffmpeg or "ffmpeg", source_url, local_url(target, port=self._hub_port))
            process = self._factory(f"tayangan-{camera.key}", command)
            process.start()
            self._processes.append(process)
            self._paths[camera.key] = target
        log.info("%s mengirim %s: tayangan di browser diubah ke H.264 oleh FFmpeg.", camera.name, describe(info))

    def _work(self) -> None:
        while not self._halt.is_set():
            self.check_once()
            if all(self.path_for(key) is not None for key in self._cameras):
                return
            self._halt.wait(self._retry_seconds)
