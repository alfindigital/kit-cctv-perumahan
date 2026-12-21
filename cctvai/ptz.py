"""Gerak kamera (kiri, kanan, atas, bawah, perbesar, perkecil, preset) lewat ONVIF PTZ, aman dipanggil dari banyak thread."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Sequence

from .config import CameraConfig
from .errors import KitError
from .onvif import OnvifClient, OnvifError, Preset, PtzTarget, device_url

SPEED = 0.5
DIRECTIONS: dict[str, tuple[float, float, float]] = {
    "kiri": (-SPEED, 0.0, 0.0),
    "kanan": (SPEED, 0.0, 0.0),
    "atas": (0.0, SPEED, 0.0),
    "bawah": (0.0, -SPEED, 0.0),
    "perbesar": (0.0, 0.0, SPEED),
    "perkecil": (0.0, 0.0, -SPEED),
}
# Rem di sisi komputer: bila browser tidak pernah mengirim "berhenti" (misalnya tab ditutup), kamera tetap dihentikan.
AUTO_STOP_SECONDS = 5.0
# Kamera yang tidak menjawab ditanya lagi paling sering sekali per jarak waktu ini.
RETRY_SECONDS = 60.0
LOG = logging.getLogger("cctvai.ptz")

ClientFactory = Callable[[str, str | None, str | None], OnvifClient]


def _default_factory(url: str, user: str | None, password: str | None) -> OnvifClient:
    return OnvifClient(url, user, password)


class PtzCamera:
    """Satu kamera yang bisa digerakkan. Semua perintah berjalan satu per satu (satu kunci)."""

    def __init__(
        self,
        camera: CameraConfig,
        auto_stop: float = AUTO_STOP_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        client_factory: ClientFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._camera = camera
        self._auto_stop = auto_stop
        self._retry_seconds = retry_seconds
        self._factory = client_factory or _default_factory
        self._clock = clock
        self._lock = threading.Lock()
        self._client: OnvifClient | None = None
        self._target: PtzTarget | None = None
        self._no_ptz = False
        self._retry_at: float | None = None
        self._timer: threading.Timer | None = None
        # Nomor rem: timer lama yang sudah terlanjur jalan (menunggu kunci) dibatalkan dengan mengganti nomor ini.
        self._brake_id = 0

    def available(self) -> bool:
        with self._lock:
            return self._resolve()

    def move(self, direction: str) -> None:
        if direction not in DIRECTIONS:
            raise KitError(
                f'Arah gerak "{direction}" tidak dikenal. Arah yang bisa dipakai: {", ".join(DIRECTIONS)}.'
            )
        pan, tilt, zoom = DIRECTIONS[direction]
        with self._lock:
            target = self._require()
            try:
                self._send(lambda client: client.continuous_move(target, pan, tilt, zoom))
            finally:
                # Jawaban bisa hilang padahal kamera sudah bergerak, jadi rem tetap dinyalakan walau pengiriman gagal.
                self._start_brake()

    def stop(self) -> None:
        with self._lock:
            self._cancel_brake()
            if self._target is None and not self._resolve():
                return
            target = self._target
            self._send(lambda client: client.stop(target))

    def presets(self) -> list[Preset]:
        with self._lock:
            if not self._resolve():
                return []
            target = self._target
            return self._send(lambda client: client.presets(target))

    def goto(self, token: str) -> None:
        with self._lock:
            target = self._require()
            self._send(lambda client: client.goto_preset(target, token))

    def close(self) -> None:
        with self._lock:
            # Rem yang masih menunggu berarti kamera mungkin masih bergerak: hentikan sekarang, bukan dibiarkan.
            moving = self._timer is not None and self._target is not None
            self._cancel_brake()
            if moving:
                target = self._target
                try:
                    self._send(lambda client: client.stop(target))
                except KitError as exc:
                    LOG.warning("Kamera %s tidak bisa dihentikan saat ditutup: %s", self._camera.key, exc)
            if self._client is not None:
                self._client.close()
            self._client = None
            self._target = None
            self._no_ptz = False
            self._retry_at = None

    # Semua metode di bawah ini dipanggil dengan kunci sudah dipegang.

    def _new_client(self) -> OnvifClient:
        if self._client is None:
            camera = self._camera
            self._client = self._factory(device_url(camera.onvif_url or ""), camera.onvif_user, camera.onvif_password)
        return self._client

    def _send(self, command: Callable[[OnvifClient], object]):
        """Jalankan satu perintah. Bila kamera menolak tanda tangan (jamnya bisa melompat), buat klien baru sekali."""
        try:
            return command(self._new_client())
        except OnvifError as exc:
            if exc.kind != "auth":
                raise
        LOG.info("Kamera %s menolak tanda tangan ONVIF; mencoba lagi dengan membaca jam kamera ulang.", self._camera.key)
        if self._client is not None:
            self._client.close()
        self._client = None
        return command(self._new_client())

    def _resolve(self) -> bool:
        """Cari tahu apakah kamera bisa digerakkan. Jawaban 'ya' dan 'tidak punya PTZ' diingat."""
        if self._target is not None:
            return True
        if self._no_ptz or not self._camera.onvif_url:
            return False
        if self._retry_at is not None and self._clock() < self._retry_at:
            return False
        try:
            target = self._send(lambda client: client.ptz_target())
        except OnvifError as exc:
            self._retry_at = self._clock() + self._retry_seconds
            LOG.warning("Kamera %s belum bisa ditanyai soal gerak: %s", self._camera.key, exc)
            return False
        self._retry_at = None
        if target is None:
            self._no_ptz = True
            return False
        self._target = target
        return True

    def _require(self) -> PtzTarget:
        if self._resolve():
            assert self._target is not None
            return self._target
        if self._no_ptz or not self._camera.onvif_url:
            raise KitError(
                f"Kamera {self._camera.name} tidak melaporkan dukungan gerak (PTZ) lewat ONVIF, "
                "jadi tombol geraknya tidak bisa dipakai."
            )
        raise KitError(
            f"Kamera {self._camera.name} belum bisa dihubungi lewat ONVIF. "
            "Pastikan kamera menyala dan alamat serta akun ONVIF di pengaturan benar, lalu coba lagi sebentar lagi."
        )

    def _start_brake(self) -> None:
        self._cancel_brake()
        timer = threading.Timer(self._auto_stop, self._brake, args=(self._brake_id,))
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _cancel_brake(self) -> None:
        self._brake_id += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _brake(self, brake_id: int) -> None:
        with self._lock:
            if brake_id != self._brake_id or self._target is None:
                return
            self._timer = None
            target = self._target
            try:
                self._send(lambda client: client.stop(target))
            except KitError as exc:
                LOG.warning("Rem otomatis gagal menghentikan kamera %s: %s", self._camera.key, exc)


class PtzPool:
    """Kumpulan PtzCamera untuk semua kamera yang punya alamat ONVIF."""

    def __init__(self, cameras: Sequence[CameraConfig], **options) -> None:
        self._keys = [camera.key for camera in cameras]
        self._cameras = {camera.key: PtzCamera(camera, **options) for camera in cameras if camera.onvif_url}

    def get(self, key: str) -> PtzCamera | None:
        return self._cameras.get(key)

    def available(self) -> dict[str, bool]:
        return {key: key in self._cameras and self._cameras[key].available() for key in self._keys}

    def close(self) -> None:
        for camera in self._cameras.values():
            camera.close()
