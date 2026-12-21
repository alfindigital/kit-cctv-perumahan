"""Layanan deteksi: gambar tiap kamera dibaca lewat hub, dikenali, dicatat sebagai kejadian, dan ditandai untuk Tampilan AI."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from . import annotate, events
from .config import CameraConfig, Config
from .detector import load_detector
from .errors import KitError
from .events import START, Change, EventLog, EventTracker
from .frames import FrameReader
from .hub import HUB_RTSP_PORT, small_or_main_url, start_hub
from .procs import shut_down
from .redact import redact
from .store import Event, Store
from .supervisor import check_writable
from .vision import inside_zone

LOG = logging.getLogger(__name__)
IDLE_SECONDS = 0.05
PURGE_EVERY_SECONDS = 3600.0
EventHook = Callable[[CameraConfig, Change, Event], None]


@dataclass(frozen=True)
class CameraStatus:
    # Gambar dari kamera ini sedang mengalir.
    online: bool
    # Jumlah gambar yang sudah diperiksa, dan waktu gambar terakhir (detik seperti time.time()).
    frames: int
    last_frame_at: float | None
    # Sebab gambar terakhir gagal diperiksa (misalnya model bermasalah), atau None bila baik-baik saja.
    problem: str | None = None


class _Lane:
    """Perlengkapan satu kamera di dalam layanan deteksi."""

    def __init__(self, camera: CameraConfig, reader: Any, tracker: EventTracker, log: EventLog) -> None:
        self.camera = camera
        self.reader = reader
        self.tracker = tracker
        self.log = log
        self.frames = 0
        self.last_frame_at: float | None = None
        self.image: tuple[bytes, float] | None = None
        self.problem: str | None = None


def describe(camera_name: str, change: Change, event: Event) -> str:
    """Satu baris untuk layar tentang kejadian yang baru mulai atau baru selesai."""
    started = f"{event.started_at:%H:%M:%S}"
    if change.kind == START:
        return f"Kejadian mulai: {event.label} di {camera_name} pukul {started} (skor {change.score * 100:.0f}%)"
    ended = event.ended_at or event.last_seen_at
    seconds = int((ended - event.started_at).total_seconds())
    return f"Kejadian selesai: {event.label} di {camera_name}, {started} sampai {ended:%H:%M:%S} ({seconds} detik)"


class DetectionService:
    """Satu utas kerja untuk semua kamera, bergiliran. Gambar yang tidak sempat diperiksa dilewati, bukan ditumpuk."""

    def __init__(
        self,
        config: Config,
        store: Store,
        hub_port: int = HUB_RTSP_PORT,
        detector: Any = None,
        reader_factory: Callable[[CameraConfig, str, float], Any] | None = None,
        on_event: EventHook | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._store = store
        self._hub_port = hub_port
        self._detector = detector
        self._reader_factory = reader_factory or (lambda camera, url, fps: FrameReader(camera.key, url, fps))
        self._on_event = on_event
        self._clock = clock
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._lanes: list[_Lane] = []

    def load(self) -> None:
        """Muat model lebih dulu, supaya model yang belum terpasang ketahuan sebelum apa pun dinyalakan."""
        if self._detector is None:
            self._detector = load_detector(self._config.detect, self._config.data_dir)

    def start(self, threaded: bool = True) -> None:
        if self._lanes:
            return
        self.load()
        closed = self._store.end_open_events()
        if closed:
            LOG.info("%s kejadian yang tertinggal terbuka dari sebelumnya sudah ditutup.", closed)
        classes = self._config.detect.classes
        for camera in self._config.cameras:
            reader = self._reader_factory(camera, small_or_main_url(camera, self._hub_port), self._config.detect.fps)
            log = EventLog(self._store, self._config.data_dir, camera.key)
            self._lanes.append(_Lane(camera, reader, EventTracker(classes), log))
        for lane in self._lanes:
            lane.reader.start()
        self._halt.clear()
        if threaded:
            self._thread = threading.Thread(target=self._work, name="deteksi", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Hentikan utas dan pembaca gambar, lalu tutup kejadian yang masih berlangsung pada saat terakhir terlihat."""
        self._halt.set()
        if self._thread is not None:
            self._thread.join(timeout=30.0)
            self._thread = None
        lanes, self._lanes = self._lanes, []
        for lane in lanes:
            lane.reader.stop()
        for lane in lanes:
            self._record(lane, lane.tracker.close(), None)

    def latest_image(self, camera_key: str) -> tuple[bytes, float] | None:
        """Gambar bertanda terbaru sebuah kamera (isi JPEG, waktu gambar), atau None bila belum ada."""
        with self._lock:
            for lane in self._lanes:
                if lane.camera.key == camera_key:
                    return lane.image
        return None

    def status(self) -> dict[str, CameraStatus]:
        with self._lock:
            return {
                lane.camera.key: CameraStatus(
                    online=bool(lane.reader.online),
                    frames=lane.frames,
                    last_frame_at=lane.last_frame_at,
                    problem=redact(lane.problem) if lane.problem else None,
                )
                for lane in self._lanes
            }

    def process_once(self) -> int:
        """Satu putaran untuk semua kamera. Hasil: jumlah gambar yang diperiksa."""
        processed = 0
        for lane in list(self._lanes):
            try:
                processed += self._process(lane)
            except Exception as exc:
                # Satu gambar yang gagal tidak boleh menghentikan deteksi. Galat yang sama dicatat sekali saja.
                problem = str(exc) if isinstance(exc, KitError) else f"{type(exc).__name__}: {exc}"
                if problem != lane.problem:
                    with self._lock:
                        lane.problem = problem
                    if isinstance(exc, KitError):
                        LOG.warning("Kamera %s: gambar dilewati. %s", lane.camera.name, exc)
                    else:
                        LOG.exception("Kamera %s: gambar dilewati karena galat tak terduga.", lane.camera.name)
        return processed

    def _process(self, lane: _Lane) -> int:
        frame = lane.reader.take()
        if frame is None:
            self._record(lane, lane.tracker.tick(self._clock()), None)
            return 0
        height, width = frame.image.shape[:2]
        zone = lane.camera.zone
        found = [item for item in self._detector.detect(frame.image) if inside_zone(item, zone, (width, height))]
        photo = annotate.render(frame.image, found, zone)
        with self._lock:
            lane.image = (photo, frame.at)
            lane.frames += 1
            lane.last_frame_at = frame.at
            lane.problem = None
        scores = events.best_scores(found, self._config.detect.classes)
        self._record(lane, lane.tracker.update(frame.at, scores), photo)
        return 1

    def _record(self, lane: _Lane, changes: list[Change], photo: bytes | None) -> None:
        for change, event in lane.log.apply(changes, photo):
            if self._on_event is not None:
                self._on_event(lane.camera, change, event)

    def _work(self) -> None:
        next_purge = 0.0
        while not self._halt.is_set():
            if time.monotonic() >= next_purge:
                next_purge = time.monotonic() + PURGE_EVERY_SECONDS
                try:
                    removed = events.purge(self._store, datetime.fromtimestamp(self._clock()))
                    if removed:
                        LOG.info("%s foto kejadian lama dihapus.", removed)
                except Exception:
                    LOG.exception("Pembersihan kejadian lama gagal dan akan dicoba lagi nanti.")
            if self.process_once() == 0:
                self._halt.wait(IDLE_SECONDS)


def run_detection(
    config: Config,
    stop: threading.Event,
    hub_port: int = HUB_RTSP_PORT,
    duration: float | None = None,
    on_event: EventHook | None = None,
) -> int:
    """Hub dan deteksi sampai stop disetel, durasi habis, atau Ctrl+C. Hasil: jumlah kejadian yang mulai."""
    config.require_cameras()
    check_writable(config.data_dir)
    started = 0

    def report(camera: CameraConfig, change: Change, event: Event) -> None:
        nonlocal started
        if change.kind == START:
            started += 1
        LOG.info(describe(camera.name, change, event))
        if on_event is not None:
            on_event(camera, change, event)

    store: Store | None = None
    service: DetectionService | None = None
    hub = None
    try:
        store = Store(config.data_dir / "cctvai.db")
        service = DetectionService(config, store, hub_port=hub_port, on_event=report)
        service.load()
        hub = start_hub(config.data_dir, config.cameras, port=hub_port)
        service.start()
        detect = config.detect
        LOG.info(
            "Deteksi berjalan untuk %s kamera (%s) dengan model %s, %s gambar per detik. Tekan Ctrl+C untuk berhenti.",
            len(config.cameras),
            ", ".join(camera.name for camera in config.cameras),
            detect.custom_model.name if detect.custom_model is not None else detect.model,
            f"{detect.fps:g}",
        )
        deadline = None if duration is None else time.monotonic() + duration
        try:
            while not stop.is_set() and (deadline is None or time.monotonic() < deadline):
                stop.wait(0.2)
        except KeyboardInterrupt:
            pass
        LOG.info("Menutup deteksi dengan rapi, tunggu sebentar...")
    finally:
        shut_down(
            None if service is None else service.stop,
            None if hub is None else hub.stop,
            None if store is None else store.close,
        )
    return started
