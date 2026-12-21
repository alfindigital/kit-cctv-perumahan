"""Kirim video dan teks ke Telegram. Galat dari Telegram digolongkan supaya pengunggah tahu harus berbuat apa."""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from telegram import Bot
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.request import HTTPXRequest

from .errors import KitError
from .redact import redact, register_secret

TOKEN_HINT = "Token bot ditolak Telegram. Salin ulang token dari @BotFather ke [telegram] token di pengaturan.ini."
CHAT_HINT = (
    "Telegram tidak menemukan chat tujuan, atau bot belum boleh mengirim ke sana. Kirim pesan apa saja ke bot "
    "(untuk channel atau grup: jadikan bot admin di sana), lalu lihat ID yang benar dengan: python -m cctvai telegram-id"
)
NETWORK_HINT = "Internet atau Telegram sedang tidak terjangkau."
TOO_LARGE_HINT = "Telegram menolak berkas karena terlalu besar."
BUSY_HINT = "Bot ini sedang dipakai program lain (mungkin cctvai berjalan di jendela lain). Hentikan yang lain dulu, lalu ulangi."
ALLOWED_UPDATES = ["message", "channel_post", "my_chat_member"]
# Penolakan yang berlaku untuk seluruh chat (chat tidak dikenal, atau bot belum diberi hak kirim di sana), bukan salah klipnya.
CHAT_MARKS = (
    "chat not found",
    "chat_id",
    "peer_id_invalid",
    "not enough rights",
    "need administrator rights",
    "have no rights",
    "forbidden",
    "chat_restricted",
)
# Telegram kadang menjawab unggahan klip besar lebih dari 30 detik sesudah unggah selesai; tanpa batas lebih panjang kit mengulang kirim.
MEDIA_READ_SECONDS = 120.0
# Tambahan batas baca untuk getUpdates: python-telegram-bot sudah menambahkan lama tunggu panjang (timeout) ke batas baca ini.
POLL_EXTRA_READ_SECONDS = 10.0
LOG = logging.getLogger("cctvai.sender")


class SendError(KitError):
    """Galat kirim yang sudah digolongkan: token, chat, flood, network, too_large, other, atau missing."""

    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class ChatInfo:
    chat_id: int
    kind: str
    title: str


@dataclass(frozen=True)
class IncomingMessage:
    update_id: int
    chat_id: int
    chat_kind: str
    sender_id: int | None
    text: str


def translate_error(exc: TelegramError) -> SendError:
    """Ubah galat python-telegram-bot menjadi SendError berpesan bahasa awam."""
    text = redact(str(exc))
    low = text.lower()
    if isinstance(exc, RetryAfter):
        # Di python-telegram-bot 22 nilainya angka detik; versi mendatang memakai timedelta. Dua bentuk itu ditangani.
        wait = exc.retry_after
        seconds = wait.total_seconds() if isinstance(wait, timedelta) else float(wait)
        message = f"Telegram meminta menunggu {int(seconds)} detik sebelum mengirim lagi."
        return SendError("flood", message, retry_after=seconds)
    if isinstance(exc, InvalidToken):
        return SendError("token", TOKEN_HINT)
    if isinstance(exc, (Forbidden, ChatMigrated)):
        return SendError("chat", CHAT_HINT)
    if isinstance(exc, Conflict):
        return SendError("other", BUSY_HINT)
    # BadRequest adalah turunan NetworkError, jadi harus diperiksa lebih dulu.
    if isinstance(exc, BadRequest):
        if any(mark in low for mark in CHAT_MARKS):
            return SendError("chat", CHAT_HINT)
        if "too large" in low or "too big" in low:
            return SendError("too_large", TOO_LARGE_HINT)
        return SendError("other", f"Telegram menolak permintaan: {text}")
    if isinstance(exc, (TimedOut, NetworkError)):
        if "(413)" in text or "entity too large" in low:
            return SendError("too_large", TOO_LARGE_HINT)
        return SendError("network", NETWORK_HINT)
    return SendError("other", f"Telegram menolak permintaan: {text}")


def _chat_info(chat) -> ChatInfo:
    kind = str(getattr(chat.type, "value", chat.type))
    return ChatInfo(chat.id, kind, chat.title or chat.full_name or chat.username or "")


class TelegramSender:
    """Pembungkus sederhana (tanpa async) di atas python-telegram-bot, dengan satu event loop milik sendiri."""

    def __init__(
        self,
        token: str,
        base_url: str | None = None,
        media_timeout: float = 600.0,
        read_timeout: float = 30.0,
        media_read_timeout: float = MEDIA_READ_SECONDS,
    ) -> None:
        register_secret(token)
        self._media_read_timeout = media_read_timeout
        self._loop = asyncio.new_event_loop()
        self._lock = threading.Lock()
        self._ready = False
        self._request = HTTPXRequest(
            connection_pool_size=4,
            connect_timeout=10.0,
            read_timeout=read_timeout,
            write_timeout=30.0,
            pool_timeout=10.0,
            media_write_timeout=media_timeout,
        )
        self._updates_request = HTTPXRequest(
            connection_pool_size=1, connect_timeout=10.0, read_timeout=15.0, write_timeout=15.0, pool_timeout=10.0
        )
        options = {"base_url": base_url} if base_url else {}
        self._bot = Bot(token, request=self._request, get_updates_request=self._updates_request, **options)

    def _run(self, coroutine):
        """Jalankan satu pekerjaan sampai selesai. Bila dihentikan (Ctrl+C), pekerjaan dibatalkan supaya tidak terkirim ganda."""
        task = self._loop.create_task(coroutine)
        try:
            return self._loop.run_until_complete(task)
        except BaseException:
            if not task.done():
                task.cancel()
                try:
                    self._loop.run_until_complete(task)
                except BaseException:
                    pass
            raise

    def _call(self, make):
        with self._lock:
            try:
                if not self._ready:
                    self._run(self._bot.initialize())
                    self._ready = True
                return self._run(make())
            except TelegramError as exc:
                raise translate_error(exc) from None
            except OSError as exc:
                # Jaga-jaga: galat sambungan yang tidak dibungkus pustaka tetap gangguan jaringan, bukan klip rusak.
                LOG.debug("Galat sambungan mentah: %s", exc)
                raise SendError("network", NETWORK_HINT) from None

    def check(self) -> str:
        """Pastikan token diterima Telegram. Mengembalikan nama bot, contoh @toko_bot."""
        user = self._call(lambda: self._bot.get_me())
        return f"@{user.username}"

    def chat_info(self, chat_id: int) -> ChatInfo:
        """Pastikan bot mengenal sebuah chat. Menaikkan SendError jenis chat bila tidak."""
        return _chat_info(self._call(lambda: self._bot.get_chat(chat_id)))

    def send_video(
        self,
        chat_id: int,
        path: Path,
        caption: str = "",
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        try:
            handle = open(path, "rb")
        except FileNotFoundError:
            raise SendError("missing", f"Berkas {path.name} sudah tidak ada di komputer.") from None
        except OSError as exc:
            # Berkasnya ada tetapi belum bisa dibuka (misalnya sedang dipakai program lain): dicoba lagi, bukan dianggap hilang.
            raise SendError("other", f"Berkas {path.name} belum bisa dibuka ({exc.strerror or exc}).") from None
        with handle:
            self._call(
                lambda: self._bot.send_video(
                    chat_id=chat_id,
                    video=handle,
                    filename=path.name,
                    caption=caption or None,
                    duration=duration,
                    width=width,
                    height=height,
                    supports_streaming=True,
                    read_timeout=self._media_read_timeout,
                )
            )

    def send_photo(self, chat_id: int, photo: bytes, caption: str = "", filename: str = "foto.jpg") -> None:
        self._call(
            lambda: self._bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                filename=filename,
                caption=redact(caption) if caption else None,
                read_timeout=self._media_read_timeout,
            )
        )

    def send_message(self, chat_id: int, text: str) -> None:
        self._call(lambda: self._bot.send_message(chat_id=chat_id, text=redact(text)))

    def poll_chats(self, offset: int | None = None, wait_seconds: int = 5) -> tuple[list[ChatInfo], int | None]:
        """Ambil pesan baru untuk bot. Mengembalikan chat pengirimnya dan nomor urut untuk panggilan berikutnya."""
        updates = self._call(
            lambda: self._bot.get_updates(offset=offset, timeout=wait_seconds, allowed_updates=ALLOWED_UPDATES)
        )
        chats: list[ChatInfo] = []
        for update in updates:
            chat = update.effective_chat
            if chat is None:
                continue
            info = _chat_info(chat)
            if info not in chats:
                chats.append(info)
        return chats, (updates[-1].update_id + 1 if updates else offset)

    def poll_messages(
        self, offset: int | None = None, wait_seconds: int = 20
    ) -> tuple[list[IncomingMessage], int | None]:
        """Ambil pesan teks baru. Postingan channel dan pesan tanpa teks dilewati, tetapi nomor urut tetap maju."""
        updates = self._call(
            lambda: self._bot.get_updates(
                offset=offset,
                timeout=wait_seconds,
                allowed_updates=["message"],
                read_timeout=POLL_EXTRA_READ_SECONDS,
            )
        )
        messages: list[IncomingMessage] = []
        for update in updates:
            message = update.message
            if message is None or not message.text:
                continue
            chat = message.chat
            sender_id = message.from_user.id if message.from_user is not None else None
            messages.append(
                IncomingMessage(update.update_id, chat.id, str(getattr(chat.type, "value", chat.type)), sender_id, message.text)
            )
        return messages, (updates[-1].update_id + 1 if updates else offset)

    def set_commands(self, commands: Sequence[tuple[str, str]]) -> None:
        """Pasang daftar perintah ke menu Telegram."""
        self._call(lambda: self._bot.set_my_commands(list(commands)))

    def close(self) -> None:
        async def shutdown():
            await self._request.shutdown()
            await self._updates_request.shutdown()

        with self._lock:
            if self._loop.is_closed():
                return
            try:
                self._loop.run_until_complete(asyncio.wait_for(shutdown(), 5))
            except Exception as exc:
                LOG.debug("Sambungan Telegram tidak tertutup rapi: %s", exc)
            finally:
                self._loop.close()
