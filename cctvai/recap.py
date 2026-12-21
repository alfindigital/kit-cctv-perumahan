"""Layanan rekap: kumpulkan kejadian, buat ringkasan dan video, lalu kirim ke Telegram."""
from __future__ import annotations

import json
import logging
import threading
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import narrator, recap_video
from .config import Config
from .errors import KitError
from .recap_plan import MONTHS, choose_highlights, summarize
from .redact import redact
from .sender import SendError
from .store import Store
from .uploader import TELEGRAM_LIMIT_BYTES

LOG = logging.getLogger("cctvai.recap")

LAST_RECAP_KEY = "rekap_terakhir"
FIRST_RECAP_HOURS = 24
RETRY_MINUTES = 10
RETRY_LIMIT_HOURS = 12
MAX_NARRATION_PHOTOS = 4
HEARTBEAT_KEY = "jalan_detak"
GAPS_KEY = "celah_pantau"
GAP_MINUTES = 10
MAX_GAPS = 50
MAX_GAP_LINES = 5
GAP_HEADER = (
    "Tidak terpantau (komputer mati atau tidur, atau program tidak berjalan), kejadian pada jam ini tidak tercatat:"
)

# Satu proses hanya menjalankan satu rekap pada satu waktu (misalnya /rekap saat rekap terjadwal berjalan).
_RUN_LOCK = threading.Lock()


@dataclass(frozen=True)
class RecapResult:
    since: datetime
    until: datetime
    events: int
    highlights: int
    video: Path | None
    narrated: bool
    video_sent: bool


@dataclass(frozen=True)
class _Prepared:
    """Isi satu rekap yang sudah disusun; percobaan ulang rekap terjadwal memakainya lagi."""

    since: datetime
    until: datetime
    lines: tuple[str, ...]
    summary: str
    photos: tuple[bytes, ...]
    narration: str | None
    video: recap_video.RecapVideo | None
    sendable: recap_video.RecapVideo | None
    events: int
    highlights: int


def _discard(prepared: _Prepared) -> None:
    """Video susunan yang tidak akan dikirim dihapus supaya tidak menumpuk."""
    if prepared.video is not None:
        with suppress(OSError):
            prepared.video.path.unlink()


def recap_since(store: Store, now: datetime) -> datetime:
    """Awal rentang rekap: rekap terjadwal terakhir yang berhasil, atau 24 jam terakhir bila belum pernah."""
    default = now - timedelta(hours=FIRST_RECAP_HOURS)
    raw = store.get_value(LAST_RECAP_KEY)
    if raw is None:
        return default
    try:
        moment = datetime.fromisoformat(raw)
        if moment.tzinfo is not None:
            raise ValueError("zona waktu")
    except ValueError:
        LOG.warning("Catatan waktu rekap terakhir rusak, rekap memakai %d jam terakhir.", FIRST_RECAP_HOURS)
        return default
    return moment


def beat(store: Store, now: datetime) -> None:
    """Detak jalan: catat waktu sekarang.

    Detak sebelumnya yang lebih tua dari GAP_MINUTES berarti tidak ada yang memantau di antaranya (komputer mati atau
    tidur, atau program tidak berjalan), jadi rentang itu dicatat sebagai jam tidak terpantau untuk rekap.
    """
    last = _stored_time(store, HEARTBEAT_KEY)
    if last is not None and now - last > timedelta(minutes=GAP_MINUTES):
        gaps = _gaps(store)
        if gaps and last <= gaps[-1][1]:
            gaps[-1] = (gaps[-1][0], max(now, gaps[-1][1]))
        else:
            gaps.append((last, now))
        stored = [[start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")] for start, end in gaps]
        store.set_value(GAPS_KEY, json.dumps(stored[-MAX_GAPS:]))
    store.set_value(HEARTBEAT_KEY, now.isoformat(timespec="seconds"))


def unmonitored(store: Store, since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    """Jam tidak terpantau di dalam rentang rekap, dipotong ke rentang itu; yang tersisa kurang dari GAP_MINUTES dilewati.

    Detak terakhir yang lebih tua dari GAP_MINUTES juga dihitung, sampai until: rekap lewat perintah saat jalan tidak
    berjalan, atau rekap yang berjalan sesaat setelah komputer bangun sebelum detak berikutnya tercatat.
    """
    spans = _gaps(store)
    last = _stored_time(store, HEARTBEAT_KEY)
    if last is not None and until - last > timedelta(minutes=GAP_MINUTES):
        spans.append((last, until))
    found = []
    for start, end in spans:
        start, end = max(start, since), min(end, until)
        if end - start >= timedelta(minutes=GAP_MINUTES):
            found.append((start, end))
    return sorted(found)


def _gap_lines(gaps: list[tuple[datetime, datetime]]) -> list[str]:
    if not gaps:
        return []
    lines = [GAP_HEADER]
    lines += [f"- {_short(start)} sampai {_short(end)}" for start, end in gaps[:MAX_GAP_LINES]]
    if len(gaps) > MAX_GAP_LINES:
        lines.append(f"- dan {len(gaps) - MAX_GAP_LINES} rentang lain")
    return lines


def _short(moment: datetime) -> str:
    return f"{moment.day} {MONTHS[moment.month - 1]} {moment:%H:%M}"


def _stored_time(store: Store, key: str) -> datetime | None:
    raw = store.get_value(key)
    if raw is None:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment if moment.tzinfo is None else None


def _gaps(store: Store) -> list[tuple[datetime, datetime]]:
    raw = store.get_value(GAPS_KEY)
    if raw is None:
        return []
    try:
        gaps = [(datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in json.loads(raw)]
        if any(moment.tzinfo is not None for gap in gaps for moment in gap):
            raise ValueError("zona waktu")
    except (ValueError, TypeError):
        LOG.warning("Catatan jam tidak terpantau rusak dan diabaikan.")
        return []
    return gaps


def next_recap_at(now: datetime, at_minutes: int) -> datetime:
    """Jadwal rekap berikutnya yang lebih akhir dari now (tepat di jam rekap berarti besok)."""
    candidate = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=at_minutes)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


class RecapService:
    def __init__(
        self,
        config: Config,
        store: Store,
        sender,
        narrate_fn=narrator.narrate,
        video_fn=recap_video.build_recap_video,
        clock: Callable[[], datetime] = datetime.now,
        note: str | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._sender = sender
        self._narrate = narrate_fn
        self._video = video_fn
        self._clock = clock
        # Baris keadaan sesudah ringkasan, misalnya deteksi mati sejak jalan dinyalakan.
        self._note = note
        # Susunan rekap terjadwal yang teksnya gagal terkirim, untuk percobaan ulang berikutnya.
        self._pending: _Prepared | None = None

    def run(self, chat_id: int, scheduled: bool) -> RecapResult:
        """Buat dan kirim satu rekap. SendError dari teks diteruskan; hanya rekap terjadwal yang terkirim memajukan rentang.

        Video yang gagal dikirim sesudah teks sampai hanya dikabarkan, supaya percobaan ulang tidak mengirim teks berkali-kali.
        Rekap terjadwal yang teksnya gagal terkirim disimpan sampai jadwal rekap berikutnya: percobaan ulang memakai
        rentang, video, dan narasinya lagi (narasi yang gagal diminta lagi), jadi video tidak disusun ulang dan narasi
        yang berhasil tidak diminta dua kali.
        """
        with _RUN_LOCK:
            return self._run(chat_id, scheduled)

    def _run(self, chat_id: int, scheduled: bool) -> RecapResult:
        now = self._clock().replace(microsecond=0)
        prepared = self._take_pending(now) if scheduled else None
        if prepared is None:
            prepared = self._prepare(now)
        else:
            LOG.info("Percobaan ulang rekap memakai susunan rekap sampai %s.", _short(prepared.until))
        if prepared.narration is None and prepared.events and self._config.ai.enabled:
            narration = self._narrate(self._config.ai, prepared.summary, list(prepared.photos))
            prepared = replace(prepared, narration=narration or None)
        text = "\n".join(prepared.lines)
        if prepared.narration:
            text += "\n\nNarasi AI: " + prepared.narration

        try:
            self._sender.send_message(chat_id, text)
        except Exception:
            if scheduled:
                # Dicoba lagi tiap RETRY_MINUTES memakai susunan ini, jadi videonya tidak disusun ulang.
                self._pending = prepared
            else:
                _discard(prepared)
            raise
        video_sent = False
        sendable = prepared.sendable
        if sendable is not None:
            caption = f"Video rekap: {sendable.parts} sorotan, {round(sendable.seconds)} detik"
            try:
                self._sender.send_video(
                    chat_id,
                    sendable.path,
                    caption,
                    duration=round(sendable.seconds),
                    width=recap_video.OUT_WIDTH,
                    height=recap_video.OUT_HEIGHT,
                )
                video_sent = True
            except SendError as exc:
                self._video_failed(chat_id, sendable.path, redact(str(exc)))
        if scheduled:
            self._store.set_value(LAST_RECAP_KEY, prepared.until.isoformat(timespec="seconds"))
        recap_video.purge_old(self._config.data_dir / recap_video.RECAP_FOLDER, now)
        LOG.info("Rekap terkirim: %d kejadian, %d sorotan.", prepared.events, prepared.highlights)
        return RecapResult(
            since=prepared.since,
            until=prepared.until,
            events=prepared.events,
            highlights=prepared.highlights,
            video=prepared.video.path if prepared.video is not None else None,
            narrated=bool(prepared.narration),
            video_sent=video_sent,
        )

    def _take_pending(self, now: datetime) -> _Prepared | None:
        pending, self._pending = self._pending, None
        if pending is not None and now >= next_recap_at(pending.until, self._config.recap.at_minutes):
            # Jadwal rekap berikutnya sudah tiba, jadi rekap disusun baru sejak rekap terakhir yang terkirim.
            # Percobaan ulang (RecapClock berhenti RETRY_LIMIT_HOURS sesudah gagal pertama) jatuh sebelum jadwal itu.
            _discard(pending)
            return None
        return pending

    def _prepare(self, until: datetime) -> _Prepared:
        since = recap_since(self._store, until)
        events = self._store.events_in(since, until, limit=-1)  # -1: tanpa batas, rekap memuat semua kejadian
        closed = self._config.detect.closed_hours
        summary = summarize(events, closed, since, until)
        highlights = choose_highlights(events, closed, self._config.recap.max_seconds)
        out_dir = self._config.data_dir / recap_video.RECAP_FOLDER

        video = None
        lines = [summary, *_gap_lines(unmonitored(self._store, since, until))]
        if self._note:
            lines.append(self._note)
        if highlights:
            names = {camera.key: camera.name for camera in self._config.cameras}
            try:
                video = self._video(self._store, highlights, names, out_dir, until)
            except (KitError, OSError) as exc:
                reason = redact(str(exc))
                LOG.warning("Video rekap tidak bisa dibuat: %s", reason)
                lines.append(f"Video rekap tidak bisa dibuat: {reason}")
        sendable = video
        if video is not None:
            size = video.path.stat().st_size
            if size > TELEGRAM_LIMIT_BYTES:
                megabytes = size / 1_000_000
                LOG.warning("Video rekap terlalu besar untuk Telegram (%.1f MB) dan tidak dikirim.", megabytes)
                lines.append(
                    f"Video rekap terlalu besar untuk dikirim lewat Telegram ({megabytes:.1f} MB), "
                    f"tersimpan di folder {recap_video.RECAP_FOLDER} sebagai {video.path.name}."
                )
                sendable = None
        photos = self._photos(events, highlights) if events and self._config.ai.enabled else []
        return _Prepared(
            since=since,
            until=until,
            lines=tuple(lines),
            summary=summary,
            photos=tuple(photos),
            narration=None,
            video=video,
            sendable=sendable,
            events=len(events),
            highlights=len(highlights),
        )

    def _video_failed(self, chat_id: int, path: Path, reason: str) -> None:
        """Teks rekap sudah sampai: catat, kabari pemilik sekali, dan anggap rekap terkirim (videonya tetap tersimpan)."""
        LOG.warning("Video rekap gagal dikirim (%s); teks rekap sudah terkirim.", reason)
        note = (
            f"Video rekap gagal dikirim: {reason.rstrip('.')}. "
            f"Videonya tersimpan di folder {recap_video.RECAP_FOLDER} sebagai {path.name}."
        )
        try:
            self._sender.send_message(chat_id, note)
        except SendError as exc:
            LOG.warning("Kabar video rekap gagal ikut tidak terkirim: %s", redact(str(exc)))

    @staticmethod
    def _photos(events, highlights) -> list[bytes]:
        """Foto kejadian dari sorotan berskor tertinggi, paling banyak empat; berkas yang tidak terbaca dilewati."""
        by_id = {event.id: event for event in events}
        photos: list[bytes] = []
        for item in sorted(highlights, key=lambda highlight: highlight.score, reverse=True):
            if len(photos) >= MAX_NARRATION_PHOTOS:
                break
            photo = by_id[item.event_id].photo
            if photo is None:
                continue
            try:
                photos.append(photo.read_bytes())
            except OSError as exc:
                LOG.warning("Foto kejadian %s tidak terbaca untuk narasi (%s) dan dilewati.", photo.name, type(exc).__name__)
        return photos
