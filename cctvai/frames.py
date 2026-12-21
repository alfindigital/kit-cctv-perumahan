"""Mengambil gambar dari siaran lokal: FFmpeg mengecilkan dan mengirim gambar mentah, kit menyimpan yang terbaru."""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import numpy as np

from .probe import SHIELD_FLAGS, ProbeError, StreamInfo, probe
from .procs import BACKOFF_SECONDS, next_delay
from .redact import redact
from .tools import find_ffmpeg, find_ffprobe

LOG = logging.getLogger(__name__)
HUB_WAITING = (
    "Kamera ini belum mengirim gambar. Pastikan kamera menyala dan tersambung ke Wi-Fi, alamat IP-nya masih sama "
    "dengan di pengaturan.ini, dan kata sandinya benar. Untuk memeriksanya, jalankan: python -m cctvai cek"
)
FRAME_LIMIT = 640
# Sambungan yang sempat mengirim gambar sebanyak ini dianggap sehat, jadi jeda coba lagi kembali ke awal.
STABLE_FRAMES = 10


@dataclass(frozen=True)
class Frame:
    # Gambar merah-hijau-biru berbentuk (tinggi, lebar, 3). Hanya untuk dibaca.
    image: np.ndarray
    # Waktu gambar diterima, dalam detik seperti time.time().
    at: float


def frame_size(width: int, height: int, limit: int = FRAME_LIMIT) -> tuple[int, int]:
    """Ukuran gambar untuk deteksi: sisi terpanjang paling banyak limit, bentuk dijaga, angkanya genap."""
    scale = min(1.0, limit / max(width, height))
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def build_frame_command(ffmpeg: str, url: str, width: int, height: int, fps: float) -> list[str]:
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "10000000"]
    command += ["-i", url, "-an", "-vf", f"fps={fps:g},scale={width}:{height}", "-pix_fmt", "rgb24"]
    command += ["-f", "rawvideo", "pipe:1"]
    return command


def _spawn(command: Sequence[str]) -> Any:
    return subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=SHIELD_FLAGS
    )


class FrameReader:
    """Satu utas per kamera: menjaga FFmpeg tetap jalan dan menyimpan gambar terbaru saja."""

    def __init__(
        self,
        name: str,
        url: str,
        fps: float,
        ffmpeg: str | None = None,
        spawn: Callable[[Sequence[str]], Any] = _spawn,
        probe_fn: Callable[..., StreamInfo] = probe,
        backoff: Sequence[float] = BACKOFF_SECONDS,
    ) -> None:
        self.name = name
        self.frames_read = 0
        self._url = url
        self._fps = fps
        self._ffmpeg = ffmpeg
        self._spawn = spawn
        self._probe = probe_fn
        self._backoff = backoff
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: Any = None
        self._latest: Frame | None = None
        self._online = False
        self._announced: tuple[bool, str] | None = None
        self._last_error = ""

    @property
    def online(self) -> bool:
        with self._lock:
            return self._online

    def start(self) -> None:
        if self._thread is not None:
            return
        # Dicari sekarang supaya FFmpeg yang belum terpasang langsung ketahuan, bukan diam-diam di utas.
        self._ffmpeg = self._ffmpeg or find_ffmpeg()
        if self._probe is probe:
            find_ffprobe()
        self._halt.clear()
        self._thread = threading.Thread(target=self._work, name=f"gambar-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        with self._lock:
            process = self._process
        if process is not None:
            process.kill()
        if self._thread is not None:
            self._thread.join(timeout=15.0)
            self._thread = None
        with self._lock:
            self._latest = None
            self._online = False

    def take(self) -> Frame | None:
        """Gambar terbaru yang belum pernah diambil, atau None bila belum ada yang baru."""
        with self._lock:
            frame, self._latest = self._latest, None
            return frame

    def _mark(self, online: bool, message: str) -> None:
        """Catat keadaan kamera. Pesan yang sama tidak diulang setiap kali mencoba lagi."""
        with self._lock:
            self._online = online
            changed, self._announced = self._announced != (online, message), (online, message)
        if changed:
            LOG.info("Kamera %s: %s", self.name, message)

    def _work(self) -> None:
        failures = 0
        while not self._halt.is_set():
            try:
                received = self._session()
            except Exception as exc:  # galat apa pun tidak boleh menghentikan pembaca untuk selamanya
                received = 0
                reason = redact(str(exc)) or type(exc).__name__
                self._mark(False, f"gambar untuk deteksi belum bisa dibaca ({reason}). Dicoba lagi.")
            if received >= STABLE_FRAMES:
                failures = 0
            delay = next_delay(failures, self._backoff)
            failures += 1
            self._halt.wait(delay)

    def _drain(self, stream: Any) -> None:
        for raw in iter(stream.readline, b""):
            line = redact(raw.decode("utf-8", "replace").strip())
            if line:
                self._last_error = line
            LOG.debug("Kamera %s, FFmpeg: %s", self.name, line)

    def _session(self) -> int:
        """Satu kali sambung: periksa siaran, jalankan FFmpeg, baca gambar sampai putus. Hasil: jumlah gambar."""
        try:
            info = self._probe(self._url, 10.0)
            if not info.width or not info.height:
                raise ProbeError("invalid", "ukuran gambar belum diketahui")
        except ProbeError as exc:
            # Siaran dibaca dari hub lokal, bukan dari kamera. "Tidak ada" berarti kamera belum mengirim gambar ke
            # hub; sebab sebenarnya hanya tampil di catatan rinci hub, jadi pembeli diarahkan ke perintah cek.
            reason = HUB_WAITING if exc.reason == "not_found" else str(exc)
            self._mark(False, f"gambar untuk deteksi belum bisa dibaca. {reason}")
            return 0
        width, height = frame_size(info.width, info.height)
        size = width * height * 3
        self._last_error = ""
        process = self._spawn(build_frame_command(self._ffmpeg or "ffmpeg", self._url, width, height, self._fps))
        with self._lock:
            self._process = process
        drain = threading.Thread(target=self._drain, args=(process.stderr,), daemon=True)
        drain.start()
        received = 0
        try:
            while not self._halt.is_set():
                data = process.stdout.read(size)
                if len(data) < size:
                    break
                image = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
                with self._lock:
                    self._latest = Frame(image=image, at=time.time())
                    self.frames_read += 1
                received += 1
                if received == 1:
                    self._mark(True, f"gambar untuk deteksi diterima ({width}x{height})")
        finally:
            process.kill()
            process.wait(timeout=10)
            with self._lock:
                self._process = None
        if self._halt.is_set():
            return received
        if received:
            self._mark(False, "siaran terputus, mencoba menyambung lagi")
        else:
            drain.join(2.0)
            self._mark(False, f"FFmpeg berhenti tanpa memberi gambar. {self._last_error or 'Tanpa keterangan.'}")
        return received
