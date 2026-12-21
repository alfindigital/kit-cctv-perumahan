"""Bot perintah Telegram khusus pemilik: membaca pesan lewat getUpdates di utas sendiri dan meneruskan perintah ke penangan."""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Mapping
from typing import Callable

from .redact import redact
from .sender import BUSY_HINT, IncomingMessage, SendError

COMMANDS = (
    ("status", "Keadaan kamera, rekaman, dan kejadian hari ini"),
    ("foto", "Foto terbaru tiap kamera"),
    ("rekap", "Rekap sejak rekap terakhir"),
    ("id", "ID chat ini"),
)
HELP_TEXT = (
    "Perintah yang tersedia:\n"
    "/status - keadaan kamera, rekaman, dan kejadian hari ini\n"
    "/foto - foto terbaru tiap kamera\n"
    "/rekap - rekap sejak rekap terakhir\n"
    "/id - ID chat ini"
)
UNKNOWN_TEXT = "Perintah tidak dikenal. Kirim /start untuk melihat daftar perintah."
POLL_SECONDS = 10
CONFLICT_PAUSE = 60.0
IGNORE_LOG_SECONDS = 3600.0
NETWORK_PAUSES = (5.0, 15.0, 30.0, 60.0)
STOP_EXTRA_SECONDS = 5.0
LOG = logging.getLogger("cctvai.bot")
_COMMAND = re.compile(r"/([A-Za-z0-9_]+)(?:@\w+)?(?:\s|$)")

Handler = Callable[[IncomingMessage], None]


def parse_command(text: str) -> str | None:
    """'/Status@toko_bot argumen' menjadi 'status'. Teks yang bukan perintah menjadi None."""
    found = _COMMAND.match(text.strip())
    return found.group(1).lower() if found else None


def _ascii(text: str) -> str:
    return redact(text).encode("ascii", "replace").decode("ascii")


class BotCommands:
    """Melayani perintah dari pemilik saja (pengirim pesan, di chat pribadi maupun grup)."""

    def __init__(
        self,
        sender,
        owner_id: int,
        handlers: Mapping[str, Handler],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sender = sender
        self._owner_id = owner_id
        self._handlers = dict(handlers)
        self._clock = clock
        self._offset: int | None = None
        self._ignored_at: dict[int, float] = {}
        self._conflict_logged = False
        self._network_failures = 0
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self.poll_seconds = POLL_SECONDS
        # Jeda yang bisa diganti tes: mengembalikan True bila bot diminta berhenti selama jeda.
        self.pause: Callable[[float], bool] = self._halt.wait

    def poll_once(self, wait_seconds: int = POLL_SECONDS) -> int:
        """Baca pesan baru dan layani perintah pemilik. Mengembalikan jumlah perintah yang dilayani."""
        messages, next_offset = self._sender.poll_messages(self._offset, wait_seconds)
        # Nomor urut maju lebih dulu supaya pesan tidak diproses dua kali walau penangan gagal.
        self._offset = next_offset
        served = 0
        for message in messages:
            if self._serve(message):
                served += 1
        return served

    def _serve(self, message: IncomingMessage) -> bool:
        if message.sender_id != self._owner_id:
            self._note_ignored(message)
            return False
        name = parse_command(message.text)
        if name is None:
            return False
        if name == "start":
            self._reply(message, HELP_TEXT)
        elif name == "id":
            self._reply(message, f"ID chat ini: {message.chat_id}")
        elif name in self._handlers:
            try:
                self._handlers[name](message)
            except Exception as exc:
                reason = _ascii(str(exc)) or type(exc).__name__
                LOG.warning("Perintah /%s gagal: %s", name, reason)
                self._reply(message, f"Perintah /{name} gagal: {reason}")
        else:
            self._reply(message, UNKNOWN_TEXT)
        return True

    def _reply(self, message: IncomingMessage, text: str) -> None:
        try:
            self._sender.send_message(message.chat_id, text)
        except SendError as exc:
            LOG.warning("Jawaban ke chat %s tidak terkirim: %s", message.chat_id, _ascii(str(exc)))

    def _note_ignored(self, message: IncomingMessage) -> None:
        now = self._clock()
        last = self._ignored_at.get(message.chat_id)
        if last is not None and now - last < IGNORE_LOG_SECONDS:
            return
        self._ignored_at[message.chat_id] = now
        LOG.info("Pesan dari bukan pemilik di chat %s diabaikan.", message.chat_id)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._halt.clear()
        self._thread = threading.Thread(target=self._loop, name="bot", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(self.poll_seconds + STOP_EXTRA_SECONDS)

    def _loop(self) -> None:
        try:
            self._sender.set_commands(COMMANDS)
        except SendError as exc:
            LOG.warning("Menu perintah Telegram tidak terpasang: %s", _ascii(str(exc)))
        while not self._halt.is_set():
            pause = self._step()
            if pause and self.pause(pause):
                break

    def _step(self) -> float:
        """Satu putaran baca. Mengembalikan lama jeda sebelum putaran berikutnya (0 bila tidak perlu)."""
        try:
            self.poll_once(self.poll_seconds)
        except SendError as exc:
            return self._poll_failed(exc)
        except Exception as exc:
            LOG.warning("Bot perintah mengalami galat %s: %s", type(exc).__name__, _ascii(str(exc)))
            return NETWORK_PAUSES[-1]
        self._network_failures = 0
        return 0.0

    def _poll_failed(self, exc: SendError) -> float:
        if exc.kind == "network":
            pause = NETWORK_PAUSES[min(self._network_failures, len(NETWORK_PAUSES) - 1)]
            self._network_failures += 1
            return pause
        self._network_failures = 0
        if str(exc) == BUSY_HINT:
            if not self._conflict_logged:
                self._conflict_logged = True
                LOG.warning("%s", BUSY_HINT)
            return CONFLICT_PAUSE
        if exc.kind == "flood" and exc.retry_after:
            return float(exc.retry_after)
        LOG.warning("Bot perintah tidak bisa membaca pesan: %s", _ascii(str(exc)))
        return CONFLICT_PAUSE
