"""Antrean kabar dan alarm ke pemilik: disimpan di catatan supaya tidak hilang saat internet putus."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .sender import SendError
from .store import OutboxItem, Store

KABAR = "kabar"
ALARM = "alarm"
LATE_SECONDS = 300
MAX_AGE_HOURS = 24
MAX_OTHER_ATTEMPTS = 5
RETRY_SECONDS = (10, 30, 60, 120, 300)
CONFIG_PAUSE = 300
LOOP_SECONDS = 2.0
STOP_WAIT_SECONDS = 10.0
LOG = logging.getLogger("cctvai.outbox")


class Outbox:
    """Antrean kirim ke Telegram yang berurutan dan tahan internet putus. Aman dipakai dari beberapa utas."""

    def __init__(
        self,
        store: Store,
        sender,
        clock: Callable[[], datetime] = datetime.now,
        owner_chat: int | None = None,
    ) -> None:
        self._store = store
        self._sender = sender
        self._clock = clock
        self.owner_chat = owner_chat
        self._flush_lock = threading.Lock()
        self._wake = threading.Event()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._warned: set[str] = set()
        self._owner_told: set[int] = set()
        self._network_failures = 0
        self._resume_at = datetime.min

    def put_text(self, chat_id: int | None, text: str, kind: str = KABAR) -> bool:
        return self._put(chat_id, text, None, kind)

    def put_photo(self, chat_id: int | None, photo: Path | None, caption: str, kind: str = ALARM) -> bool:
        return self._put(chat_id, caption, photo, kind)

    def notify(self, text: str) -> bool:
        """Antrekan kabar ke pemilik. False bila chat pemilik belum diketahui."""
        return self.put_text(self.owner_chat, text, KABAR)

    def _put(self, chat_id: int | None, text: str, photo: Path | None, kind: str) -> bool:
        if chat_id is None:
            LOG.warning("Kabar tidak dikirim karena tujuannya belum diisi di pengaturan.ini: %s", text[:80])
            return False
        self._store.add_outbox(kind, chat_id, text, self._clock(), photo)
        self._wake.set()
        return True

    def flush_once(self) -> int:
        """Kirim kabar yang sudah jatuh tempo, berurutan. Berhenti di kegagalan jaringan supaya urutan terjaga."""
        with self._flush_lock:
            now = self._clock()
            if now < self._resume_at:
                # Kabar yang masuk sesudah kegagalan menunggu juga, supaya tidak mendahului kabar yang tertahan.
                return 0
            sent = 0
            items = self._store.due_outbox(now)
            for position, item in enumerate(items):
                outcome = self._deliver(item, now)
                if outcome == "sent":
                    sent += 1
                elif outcome == "stop":
                    # Sisanya ikut menunggu sampai saat yang sama, kalau tidak mereka mendahului kabar yang tertahan.
                    for rest in items[position + 1 :]:
                        self._store.delay_outbox(rest.id, self._resume_at, count=False)
                    break
            return sent

    def _deliver(self, item: OutboxItem, now: datetime) -> str:
        age = now - item.created_at
        if age > timedelta(hours=MAX_AGE_HOURS):
            LOG.warning("Kabar ke chat %d dibuang karena lebih dari %d jam tidak terkirim.", item.chat, MAX_AGE_HOURS)
            self._store.drop_outbox(item.id)
            return "skip"
        text = item.text
        if age.total_seconds() > LATE_SECONDS:
            text = f"Kabar tertunda dari {item.created_at:%H:%M}. {text}"
        try:
            self._send(item, text)
        except SendError as exc:
            return self._failed(item, exc, now)
        except Exception as exc:
            # Galat di luar SendError dihitung seperti penolakan biasa, supaya satu kabar bermasalah tidak menahan
            # kabar dan alarm sesudahnya selamanya.
            name = type(exc).__name__
            self._warn_once(f"galat:{name}", f"Kabar gagal dikirim karena galat tak terduga {name}.")
            return self._failed(item, SendError("other", name), now)
        self._store.drop_outbox(item.id)
        self._network_failures = 0
        self._warned.clear()
        return "sent"

    def _send(self, item: OutboxItem, text: str) -> None:
        if item.photo is not None:
            try:
                data = item.photo.read_bytes()
            except OSError as exc:
                LOG.warning("Foto kabar tidak terbaca (%s); dikirim sebagai teks saja.", exc.strerror or exc)
                data = b""
            if data:
                self._sender.send_photo(item.chat, data, text)
                return
        self._sender.send_message(item.chat, text)

    def _failed(self, item: OutboxItem, exc: SendError, now: datetime) -> str:
        if exc.kind in ("network", "flood"):
            if exc.kind == "flood" and exc.retry_after is not None:
                pause = float(exc.retry_after)
            else:
                pause = RETRY_SECONDS[min(self._network_failures, len(RETRY_SECONDS) - 1)]
            self._network_failures += 1
            self._warn_once(exc.kind, f"Kabar belum terkirim, dicoba lagi nanti: {exc}")
            self._resume_at = now + timedelta(seconds=pause)
            self._store.delay_outbox(item.id, self._resume_at, count=False)
            return "stop"
        if exc.kind in ("token", "chat"):
            self._warn_once(exc.kind, f"Kabar tertahan: {exc}")
            self._store.delay_outbox(item.id, now + timedelta(seconds=CONFIG_PAUSE))
            if exc.kind == "chat" and item.kind == ALARM and item.chat != self.owner_chat:
                self._tell_owner_once(item.chat, exc)
            return "skip"
        if item.attempts + 1 >= MAX_OTHER_ATTEMPTS:
            LOG.warning("Kabar ke chat %d dibuang setelah %d kali ditolak: %s", item.chat, MAX_OTHER_ATTEMPTS, exc)
            self._store.drop_outbox(item.id)
            return "skip"
        pause = RETRY_SECONDS[min(item.attempts, len(RETRY_SECONDS) - 1)]
        self._store.delay_outbox(item.id, now + timedelta(seconds=pause))
        return "skip"

    def _tell_owner_once(self, chat: int, exc: SendError) -> None:
        """Grup alarm bisa berubah sesudah jalan menyala (jadi supergrup, bot dikeluarkan); pemilik harus tahu."""
        if self.owner_chat is None or chat in self._owner_told:
            return
        self._owner_told.add(chat)
        self.notify(
            f"Alarm ke chat {chat} tidak terkirim. {str(exc).rstrip('.')}. "
            "Sesudah itu perbaiki chat_alarm di pengaturan.ini dan jalankan ulang."
        )

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            LOG.warning("%s", message)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._halt.clear()
        self._thread = threading.Thread(target=self._loop, name="antrean", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(STOP_WAIT_SECONDS)

    def _loop(self) -> None:
        while not self._halt.is_set():
            self._wake.clear()
            try:
                while not self._halt.is_set() and self.flush_once():
                    pass
            except Exception as exc:
                self._warn_once(f"galat:{type(exc).__name__}", f"Antrean kabar mengalami galat {type(exc).__name__}: {exc}")
            self._wake.wait(LOOP_SECONDS)
