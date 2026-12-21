"""Alarm jam tutup: orang yang mulai terlihat di luar jam buka diantrekan ke pemilik, dengan jeda per kamera."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable

from .config import CameraConfig, Config
from .events import START, Change
from .store import Event

LOG = logging.getLogger(__name__)
ALARM_LABEL = "orang"
ALARM_KIND = "alarm"


def in_closed_hours(moment: datetime, closed: tuple[int, int] | None) -> bool:
    """True bila saat itu ada di jam tutup (menit sejak tengah malam, mulai masuk dan selesai tidak)."""
    if closed is None:
        return False
    start, end = closed
    minute = moment.hour * 60 + moment.minute
    if start < end:
        return start <= minute < end
    if start > end:
        return minute >= start or minute < end
    return False


def format_hours(closed: tuple[int, int]) -> str:
    """Jam tutup sebagai teks, contoh 21:00-06:00."""
    start, end = closed
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"


class Alarm:
    """Dipanggil dari utas deteksi untuk tiap perubahan kejadian. Tidak pernah melempar galat."""

    def __init__(self, config: Config, outbox, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._outbox = outbox
        self._clock = clock
        self._last: dict[str, float] = {}
        self._logged: set[str] = set()

    def on_event(self, camera: CameraConfig, change: Change, event: Event) -> bool:
        """True bila alarm masuk antrean."""
        try:
            return self._handle(camera, change, event)
        except Exception as error:  # noqa: BLE001 - utas deteksi tidak boleh mati karena alarm
            self._log_once(
                "galat-" + type(error).__name__,
                "Alarm gagal diantrekan (%s: %s). Deteksi tetap berjalan.",
                type(error).__name__,
                error,
            )
            return False

    def _handle(self, camera: CameraConfig, change: Change, event: Event) -> bool:
        closed = self._config.detect.closed_hours
        if change.kind != START or event.label != ALARM_LABEL or closed is None:
            return False
        if not in_closed_hours(event.started_at, closed):
            return False
        chat = self._config.alarm_chat
        if chat is None:
            self._log_once("tanpa-chat", "Alarm jam tutup tidak dikirim: isi chat_pemilik atau chat_alarm di pengaturan.ini.")
            return False
        now = self._clock()
        last = self._last.get(camera.key)
        if last is not None and now - last < self._config.detect.alarm_gap_seconds:
            return False
        caption = (
            f"Ada orang di {camera.name} pukul {event.started_at:%H:%M:%S} "
            f"(jam tutup {format_hours(closed)}). Skor {round(event.score * 100)}%."
        )
        queued = self._outbox.put_photo(chat, event.photo, caption, ALARM_KIND)
        if queued:
            self._last[camera.key] = now
        return bool(queued)

    def _log_once(self, key: str, message: str, *args: object) -> None:
        if key in self._logged:
            return
        self._logged.add(key)
        LOG.warning(message, *args)
