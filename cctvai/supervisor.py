"""Program perekam utuh: hub, perekam tiap kamera, pengunggah ke Telegram, dan kabar ke pemilik bila kamera putus."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, Sequence

from .config import CameraConfig, Config
from .errors import KitError
from .hub import HUB_RTSP_PORT, start_hub
from .probe import StreamInfo, probe
from .procs import ManagedProcess
from .recorder import clips_dir, scan_completed, start_recorder
from .sender import SendError, TelegramSender
from .store import HELD, NEW, Store
from .uploader import TELEGRAM_LIMIT_BYTES, Uploader

LOOP_SECONDS = 5.0
DOWN_AFTER_SECONDS = 300.0
UP_AFTER_SECONDS = 20.0
FINAL_UPLOAD_SECONDS = 120.0
LOG = logging.getLogger("cctvai.supervisor")


class CameraWatch:
    """Mengingat sejak kapan satu kamera tidak merekam, supaya pemilik dikabari sekali saat putus dan sekali saat pulih."""

    def __init__(self, down_after: float = DOWN_AFTER_SECONDS) -> None:
        self._down_after = down_after
        self._down_since: float | None = None
        self._reported = False
        self.outage_seconds = 0.0

    def update(self, is_up: bool, now: float) -> str | None:
        """Hasil "down" setelah kamera putus lebih lama dari batas, "up" saat pulih sesudah itu, selain itu None."""
        if is_up:
            event = None
            if self._reported and self._down_since is not None:
                self.outage_seconds = now - self._down_since
                event = "up"
            self._down_since = None
            self._reported = False
            return event
        if self._down_since is None:
            self._down_since = now
        if not self._reported and now - self._down_since >= self._down_after:
            self._reported = True
            return "down"
        return None


class DiskPause:
    """Menjeda semua perekam selama ruang disk di bawah batas dan tidak ada lagi klip terkirim yang bisa dihapus.

    Klip yang belum terkirim tidak pernah dihapus, jadi satu-satunya cara supaya disk komputer tidak habis adalah
    berhenti merekam dulu. Perekaman lanjut sendiri begitu ruang disk cukup lagi.
    """

    def __init__(
        self, start: Callable[[CameraConfig], ManagedProcess], finish: Callable[[CameraConfig], None]
    ) -> None:
        self._start = start
        self._finish = finish
        self.active = False

    def update(
        self, low: bool, cameras: Sequence[CameraConfig], recorders: dict[str, ManagedProcess], uploader: Uploader
    ) -> None:
        if low and not self.active:
            self.active = True
            LOG.error(
                "Ruang disk di bawah batas dan tidak ada lagi klip terkirim yang bisa dihapus. Perekaman dijeda supaya "
                "disk tidak penuh. Kosongkan ruang disk, nanti perekaman lanjut sendiri."
            )
            for camera in cameras:
                recorders[camera.key].stop()
            for camera in cameras:
                # Perekam sudah berhenti, jadi klip terakhirnya selesai ditulis dan boleh langsung dicatat.
                self._finish(camera)
        elif not low and self.active:
            for camera in cameras:
                recorders[camera.key] = self._start(camera)
            self.active = False
            text = "Ruang disk komputer CCTV sudah cukup lagi. Perekaman dilanjutkan."
            LOG.info(text)
            uploader.notify(text)


def _span(seconds: float) -> str:
    return f"{int(round(seconds))} detik" if seconds < 90 else f"{int(round(seconds / 60))} menit"


def check_writable(folder: Path) -> None:
    """Pastikan folder data bisa ditulisi sebelum apa pun dinyalakan."""
    trial = folder / ".uji-tulis"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        trial.write_text("uji", encoding="utf-8")
        trial.unlink()
    except OSError as exc:
        raise KitError(
            f"Folder data tidak bisa ditulisi: {folder} ({exc.strerror or exc}). Pilih folder lain lewat "
            "[umum] folder_data di pengaturan.ini, contoh: folder_data = C:/cctv-data"
        ) from None


def verify_telegram(sender, config: Config) -> None:
    """Token atau chat yang salah menghentikan program saat itu juga. Internet putus tidak: klip menunggu di antrean."""
    targets = (("chat_arsip", config.telegram.chat_archive), ("chat_pemilik", config.telegram.chat_owner))
    try:
        name = sender.check()
        for key, chat_id in targets:
            if chat_id is None:
                continue
            try:
                sender.chat_info(chat_id)
            except SendError as exc:
                if exc.kind == "chat":
                    raise KitError(f"[telegram] {key} = {chat_id}: {exc}") from None
                raise
    except SendError as exc:
        if exc.kind == "token":
            raise
        LOG.warning("Telegram belum bisa dihubungi. %s Perekaman tetap jalan dan klip dikirim begitu tersambung.", exc)
        return
    LOG.info("Bot %s siap mengirim klip.", name)


def finish_last_clip(
    camera_key: str, data_dir: Path, store: Store, probe_fn: Callable[..., StreamInfo] = probe
) -> Callable[[int | None, float], None]:
    """Penangan untuk saat FFmpeg sebuah kamera berhenti: klip terakhirnya sudah selesai ditulis, jadi langsung dicatat.

    Penangan ini dipanggil ManagedProcess sesudah proses mati dan sebelum proses baru dinyalakan, jadi pada saat itu
    tidak ada FFmpeg yang sedang menulis ke folder klip kamera tersebut.
    """

    def handler(exit_code: int | None, delay: float) -> None:
        scan_completed(camera_key, clips_dir(data_dir, camera_key), store, include_newest=True, probe_fn=probe_fn)

    return handler


def _pause(stop: threading.Event, seconds: float) -> None:
    """Jeda yang bisa dipotong Ctrl+C atau stop: tidur pendek berulang, bukan satu tidur panjang."""
    deadline = time.monotonic() + seconds
    while not stop.is_set() and time.monotonic() < deadline:
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))


class RecordingService:
    """Perekam semua kamera, pemindai klip, pengunggah, dan jeda disk sebagai satu bagian yang bisa dipakai ulang.

    Hub harus sudah menyala sebelum start(). Pemanggil menjalankan run_round() berulang, lalu stop() dan finish().
    """

    def __init__(
        self,
        config: Config,
        store: Store,
        uploader: Uploader,
        hub_port: int = HUB_RTSP_PORT,
        probe_fn: Callable[..., StreamInfo] = probe,
    ) -> None:
        self._config = config
        self._store = store
        self._uploader = uploader
        self._hub_port = hub_port
        self._probe_fn = probe_fn
        self._recorders: dict[str, ManagedProcess] = {}
        self._watches = {camera.key: CameraWatch(DOWN_AFTER_SECONDS) for camera in config.cameras}
        self._last_problem: str | None = None
        self._finishers = {
            camera.key: finish_last_clip(camera.key, config.data_dir, store, probe_fn) for camera in config.cameras
        }
        self._pause = DiskPause(self._start_one, lambda camera: self._finishers[camera.key](None, 0.0))

    def _start_one(self, camera: CameraConfig) -> ManagedProcess:
        return start_recorder(
            camera,
            self._config.record,
            self._config.data_dir,
            hub_port=self._hub_port,
            probe_fn=self._probe_fn,
            on_restart=self._finishers[camera.key],
        )

    @property
    def paused(self) -> bool:
        return self._pause.active

    def start(self) -> None:
        config = self._config
        for camera in config.cameras:
            self._recorders[camera.key] = self._start_one(camera)
        LOG.info(
            "Merekam %s kamera (%s). Klip %s detik dikirim ke Telegram. Tekan Ctrl+C untuk berhenti.",
            len(config.cameras),
            ", ".join(camera.name for camera in config.cameras),
            config.record.clip_seconds,
        )

    def recording(self, key: str) -> bool:
        recorder = self._recorders.get(key)
        return recorder is not None and not self._pause.active and recorder.uptime >= UP_AFTER_SECONDS

    def run_round(self) -> None:
        try:
            self._one_round()
            self._last_problem = None
        except Exception as exc:
            # Satu putaran yang gagal tidak boleh menghentikan perekaman. Galat yang sama dicatat sekali saja.
            problem = f"{type(exc).__name__}: {exc}"
            if problem != self._last_problem:
                LOG.exception("Satu putaran kerja gagal dan akan diulang.")
            self._last_problem = problem

    def _one_round(self) -> None:
        config, uploader, recorders = self._config, self._uploader, self._recorders
        now = time.monotonic()
        try:
            for camera in config.cameras:
                scan_completed(
                    camera.key, clips_dir(config.data_dir, camera.key), self._store, probe_fn=self._probe_fn
                )
                if self._pause.active:
                    # Perekam sengaja dihentikan karena ruang disk, jadi ini bukan kamera putus.
                    continue
                watch = self._watches[camera.key]
                event = watch.update(recorders[camera.key].uptime >= UP_AFTER_SECONDS, now)
                if event == "down":
                    text = (
                        f"{camera.name} tidak mengirim gambar selama {_span(DOWN_AFTER_SECONDS)} terakhir. "
                        "Program terus mencoba menyambung. Periksa listrik dan jaringan kamera itu."
                    )
                    LOG.warning("%s Untuk memeriksa kameranya: python -m cctvai cek --ip ALAMAT-KAMERA", text)
                    uploader.notify(text)
                elif event == "up":
                    text = (
                        f"{camera.name} sudah kembali mengirim gambar "
                        f"(sempat putus sekitar {_span(watch.outage_seconds)})."
                    )
                    LOG.info(text)
                    uploader.notify(text)
        finally:
            # Pengunggah (termasuk penjaga ruang disk) dan jeda perekaman tetap jalan walau pemindaian klip gagal,
            # supaya disk yang penuh tetap bisa dilegakan.
            try:
                uploader.run_once()
            finally:
                self._pause.update(uploader.disk_low, config.cameras, recorders, uploader)

    def stop(self) -> None:
        for recorder in self._recorders.values():
            recorder.stop()

    def finish(self) -> None:
        """Sesudah perekam berhenti: klip terakhir tiap kamera dicatat, lalu antrean diproses selama masih ada klip yang
        terkirim atau dilewati (satu putaran hanya memeriksa beberapa klip)."""
        config, uploader, store = self._config, self._uploader, self._store
        for camera in config.cameras:
            folder = clips_dir(config.data_dir, camera.key)
            scan_completed(camera.key, folder, store, include_newest=True, probe_fn=self._probe_fn)
        deadline = time.monotonic() + FINAL_UPLOAD_SECONDS
        while time.monotonic() < deadline:
            report = uploader.run_once()
            if not (report.sent or report.skipped):
                break
        counts = store.counts()
        waiting = counts.get(NEW, 0) + counts.get(HELD, 0)
        if waiting:
            LOG.warning(
                "%s klip belum terkirim. Klip itu tetap disimpan dan dikirim saat perekaman dijalankan lagi.", waiting
            )


def run_recording(
    config: Config,
    stop: threading.Event,
    sender=None,
    hub_port: int = HUB_RTSP_PORT,
    limit_bytes: int = TELEGRAM_LIMIT_BYTES,
    duration: float | None = None,
    probe_fn: Callable[..., StreamInfo] = probe,
    free_bytes: Callable[[Path], int] | None = None,
) -> dict[str, int]:
    """Rekam semua kamera dan kirim klipnya sampai stop disetel, durasi habis, atau Ctrl+C.

    Mengembalikan jumlah klip di catatan per status (NEW, HELD, SENT, BROKEN dari cctvai.store).
    """
    config.require_cameras()
    config.require_telegram()
    if config.record.upload_mode != "semua":
        raise KitError(
            "[rekam] mode_unggah = kejadian butuh deteksi, jadi hanya bisa dipakai lewat: python -m cctvai jalan. "
            "Untuk perintah rekam isi: mode_unggah = semua"
        )
    check_writable(config.data_dir)
    own_sender = sender is None
    if own_sender:
        sender = TelegramSender(config.telegram.token)
    store: Store | None = None
    hub: ManagedProcess | None = None
    service: RecordingService | None = None
    try:
        verify_telegram(sender, config)
        store = Store(config.data_dir / "cctvai.db")
        owner = config.telegram.chat_owner
        uploader = Uploader(
            store,
            sender,
            config.archive_chat,
            {camera.key: camera.name for camera in config.cameras},
            config.data_dir,
            keep_hours=config.record.keep_local_hours,
            min_free_gb=config.record.min_free_gb,
            notify_chat=owner if owner is not None else config.archive_chat,
            limit_bytes=limit_bytes,
            probe_fn=probe_fn,
            free_bytes=free_bytes,
        )
        hub = start_hub(config.data_dir, config.cameras, port=hub_port)
        service = RecordingService(config, store, uploader, hub_port=hub_port, probe_fn=probe_fn)
        service.start()
        deadline = None if duration is None else time.monotonic() + duration
        try:
            while not stop.is_set() and (deadline is None or time.monotonic() < deadline):
                service.run_round()
                wait = LOOP_SECONDS if deadline is None else min(LOOP_SECONDS, max(0.0, deadline - time.monotonic()))
                _pause(stop, wait)
        except KeyboardInterrupt:
            pass
        LOG.info("Menutup rekaman dengan rapi, tunggu sebentar...")
        service.stop()
        service.finish()
        return store.counts()
    finally:
        if service is not None:
            service.stop()
        if hub is not None:
            hub.stop()
        if store is not None:
            store.close()
        if own_sender:
            sender.close()
