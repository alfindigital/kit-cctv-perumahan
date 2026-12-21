"""Menyamarkan rahasia (kata sandi kamera, token bot) di semua tulisan yang keluar ke layar."""
from __future__ import annotations

import logging
import queue
import re
import sys
import threading
import traceback

MASK = "***"

_URL_CREDENTIALS = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<user>[^/\s:@]*):(?P<password>[^/\s]+)@")
_BOT_TOKEN = re.compile(r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,}")
_secrets: set[str] = set()
_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    """Daftarkan nilai rahasia supaya selalu disamarkan, di mana pun ia muncul."""
    if value and len(value) >= 4:
        with _lock:
            _secrets.add(value)


def clear_secrets() -> None:
    with _lock:
        _secrets.clear()


def redact(text: str) -> str:
    result = _URL_CREDENTIALS.sub(lambda found: f"{found.group('scheme')}{found.group('user')}:{MASK}@", text)
    result = _BOT_TOKEN.sub(MASK, result)
    with _lock:
        known = sorted(_secrets, key=len, reverse=True)
    for secret in known:
        result = result.replace(secret, MASK)
    return result


class RedactingFormatter(logging.Formatter):
    """Pemformat catatan yang menyamarkan rahasia, termasuk di jejak galat."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class ScreenHandler(logging.StreamHandler):
    """Penulis catatan ke layar lewat utasnya sendiri.

    Di konsol lama Windows, mengeklik atau memilih teks di jendela membuat setiap tulisan ke layar menunggu sampai
    tombol ditekan. Dengan utas sendiri, yang ikut menunggu hanya utas ini, bukan rekaman, deteksi, alarm, antrean
    kabar, atau bot.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lines: queue.Queue[tuple[logging.LogRecord, str] | None] = queue.Queue()
        threading.Thread(target=self._write_lines, name="catatan-layar", daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._lines.put((record, self.format(record) + self.terminator))
        except Exception:
            self.handleError(record)

    def flush(self) -> None:
        """Tunggu sampai semua catatan yang sudah masuk tertulis ke layar."""
        self._lines.join()

    def close(self) -> None:
        self.flush()
        self._lines.put(None)
        super().close()

    def _write_lines(self) -> None:
        while True:
            entry = self._lines.get()
            try:
                if entry is None:
                    return
                record, line = entry
                try:
                    self.stream.write(line)
                    self.stream.flush()
                except Exception:
                    self.handleError(record)
            finally:
                self._lines.task_done()


_screen: ScreenHandler | None = None


def flush_logging() -> None:
    """Tunggu sampai catatan yang sudah masuk tertulis ke layar, misalnya sebelum pesan galat terakhir dicetak."""
    if _screen is not None:
        _screen.flush()


def _print_redacted(exc_type, exc, tb) -> None:
    sys.stderr.write(redact("".join(traceback.format_exception(exc_type, exc, tb))))


def setup_logging(verbose: bool = False) -> None:
    """Pasang satu keluaran catatan yang selalu menyamarkan rahasia, juga untuk galat tak terduga."""
    global _screen
    if _screen is not None:
        _screen.close()
    handler = _screen = ScreenHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy in ("httpx", "httpcore", "telegram", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    sys.excepthook = _print_redacted
    threading.excepthook = lambda args: _print_redacted(args.exc_type, args.exc_value, args.exc_traceback)
