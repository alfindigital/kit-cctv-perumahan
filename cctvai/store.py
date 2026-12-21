"""Catatan klip, kejadian, dan status di SQLite (satu berkas: <folder_data>/cctvai.db)."""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

NEW = "new"
SENT = "sent"
BROKEN = "broken"
# Berapa lama pembukaan catatan dicoba ulang bila program lain sedang membukanya pada saat yang sama.
OPEN_RETRY_SECONDS = 10.0
# Klip utuh yang berkali-kali gagal dikirim: dilewati dulu, dicoba lagi nanti, dan tidak pernah dihapus karena umur.
HELD = "held"
# Klip tanpa kejadian pada mode kejadian: tidak dikirim, dihapus menurut umur.
SKIPPED = "skipped"
# Batas panjang satu klip; dipakai untuk mencari klip yang masih mencakup suatu waktu.
MAX_CLIP_SECONDS = 600

# Setiap butir adalah satu langkah migrasi. Tahap berikutnya MENAMBAH butir baru, tidak mengubah butir lama.
# Tiap butir dijalankan dalam satu transaksi, pernyataan demi pernyataan, jadi isi butir tidak boleh memuat
# titik koma selain sebagai pemisah pernyataan.
MIGRATIONS = [
    """
    CREATE TABLE clips (
        id INTEGER PRIMARY KEY,
        camera TEXT NOT NULL,
        path TEXT NOT NULL UNIQUE,
        started_at TEXT NOT NULL,
        duration REAL,
        size_bytes INTEGER NOT NULL,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        sent_at TEXT,
        deleted_at TEXT
    );
    CREATE INDEX clips_by_status ON clips(status, started_at);
    CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        camera TEXT NOT NULL,
        label TEXT NOT NULL,
        started_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        ended_at TEXT,
        score REAL NOT NULL,
        photo TEXT
    );
    CREATE INDEX events_by_start ON events(started_at);
    CREATE INDEX events_by_camera ON events(camera, started_at);
    CREATE INDEX clips_by_camera ON clips(camera, started_at);
    """,
    """
    CREATE TABLE outbox (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        chat INTEGER NOT NULL,
        text TEXT NOT NULL,
        photo TEXT,
        created_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_at TEXT NOT NULL
    );
    CREATE INDEX outbox_by_next ON outbox(next_at, id)
    """,
]


@dataclass(frozen=True)
class Clip:
    id: int
    camera: str
    path: Path
    started_at: datetime
    duration: float | None
    size_bytes: int
    status: str
    attempts: int
    last_error: str | None
    sent_at: datetime | None
    deleted_at: datetime | None


@dataclass(frozen=True)
class Event:
    """Satu kejadian: sebuah kelas terlihat di satu kamera, dari started_at sampai ended_at (None = masih berlangsung)."""

    id: int
    camera: str
    label: str
    started_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None
    score: float
    photo: Path | None


@dataclass(frozen=True)
class OutboxItem:
    """Satu kabar ke pemilik yang menunggu terkirim (teks, atau foto dengan keterangan)."""

    id: int
    kind: str
    chat: int
    text: str
    photo: Path | None
    created_at: datetime
    attempts: int
    next_at: datetime


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _clip(row: sqlite3.Row, base: Path) -> Clip:
    return Clip(
        id=row["id"],
        camera=row["camera"],
        path=base / row["path"],
        started_at=datetime.fromisoformat(row["started_at"]),
        duration=row["duration"],
        size_bytes=row["size_bytes"],
        status=row["status"],
        attempts=row["attempts"],
        last_error=row["last_error"],
        sent_at=_time(row["sent_at"]),
        deleted_at=_time(row["deleted_at"]),
    )


def _event(row: sqlite3.Row, base: Path) -> Event:
    return Event(
        id=row["id"],
        camera=row["camera"],
        label=row["label"],
        started_at=datetime.fromisoformat(row["started_at"]),
        last_seen_at=datetime.fromisoformat(row["last_seen_at"]),
        ended_at=_time(row["ended_at"]),
        score=row["score"],
        photo=base / row["photo"] if row["photo"] else None,
    )


def _outbox(row: sqlite3.Row, base: Path) -> OutboxItem:
    return OutboxItem(
        id=row["id"],
        kind=row["kind"],
        chat=row["chat"],
        text=row["text"],
        photo=base / row["photo"] if row["photo"] else None,
        created_at=datetime.fromisoformat(row["created_at"]),
        attempts=row["attempts"],
        next_at=datetime.fromisoformat(row["next_at"]),
    )


class Store:
    """Satu sambungan SQLite yang aman dipakai dari beberapa utas (dijaga satu kunci)."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # Jalur klip disimpan relatif terhadap folder ini, supaya catatan tetap cocok bila folder data dipindah atau
        # diganti nama. Tanpa itu, semua klip yang sudah terkirim dianggap baru dan dikirim ulang.
        self._base = db_path.parent
        self._lock = threading.Lock()
        self._db = self._open(db_path)
        self._db.row_factory = sqlite3.Row

    @classmethod
    def _open(cls, db_path: Path) -> sqlite3.Connection:
        """Buka dan siapkan catatan. Bila program lain sedang menyiapkannya pada saat yang sama, tunggu lalu coba lagi."""
        deadline = time.monotonic() + OPEN_RETRY_SECONDS
        while True:
            db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
            try:
                db.execute("PRAGMA busy_timeout=5000")
                db.execute("PRAGMA journal_mode=WAL")
                cls._migrate(db)
                return db
            except sqlite3.OperationalError as exc:
                db.close()
                if "locked" not in str(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        """Tiap langkah migrasi berhasil seluruhnya atau tidak sama sekali, juga bila dua program membuka bersamaan."""

        def version() -> int:
            return db.execute("PRAGMA user_version").fetchone()[0]

        for number, script in enumerate(MIGRATIONS, start=1):
            if version() >= number:
                continue
            db.execute("BEGIN IMMEDIATE")
            try:
                # Diperiksa lagi sesudah memegang kunci tulis: program lain mungkin baru saja menjalankannya.
                if version() < number:
                    for statement in script.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f"PRAGMA user_version = {number}")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _key(self, path: Path) -> str:
        """Bentuk jalur yang disimpan: relatif terhadap folder data. Berkas di luar folder data disimpan apa adanya."""
        try:
            return path.relative_to(self._base).as_posix()
        except ValueError:
            return str(path)

    def _all(self, query: str, params: tuple = ()) -> list[Clip]:
        with self._lock:
            return [_clip(row, self._base) for row in self._db.execute(query, params).fetchall()]

    def _run(self, query: str, params: tuple = ()) -> None:
        with self._lock:
            self._db.execute(query, params)

    def add_clip(
        self,
        camera: str,
        path: Path,
        started_at: datetime,
        duration: float | None,
        size_bytes: int,
        status: str = NEW,
        last_error: str | None = None,
    ) -> Clip:
        key = self._key(path)
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO clips (camera, path, started_at, duration, size_bytes, status, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (camera, key, _stamp(started_at), duration, size_bytes, status, last_error),
            )
            row = self._db.execute("SELECT * FROM clips WHERE path = ?", (key,)).fetchone()
        return _clip(row, self._base)

    def get_clip(self, clip_id: int) -> Clip | None:
        found = self._all("SELECT * FROM clips WHERE id = ?", (clip_id,))
        return found[0] if found else None

    def known_paths(self, camera: str) -> set[str]:
        with self._lock:
            rows = self._db.execute("SELECT path FROM clips WHERE camera = ?", (camera,)).fetchall()
        return {str(self._base / row["path"]) for row in rows}

    def pending_clips(self, limit: int = 50) -> list[Clip]:
        return self._all("SELECT * FROM clips WHERE status = ? ORDER BY started_at, id LIMIT ?", (NEW, limit))

    def mark_sent(self, clip_id: int, when: datetime) -> None:
        self._run("UPDATE clips SET status = ?, sent_at = ?, last_error = NULL WHERE id = ?", (SENT, _stamp(when), clip_id))

    def mark_failed(self, clip_id: int, error: str, count: bool = True) -> None:
        self._run(
            "UPDATE clips SET attempts = attempts + ?, last_error = ? WHERE id = ?", (1 if count else 0, error, clip_id)
        )

    def mark_broken(self, clip_id: int, error: str) -> None:
        self._run("UPDATE clips SET status = ?, last_error = ? WHERE id = ?", (BROKEN, error, clip_id))

    def mark_skipped(self, clip_id: int, reason: str) -> None:
        self._run("UPDATE clips SET status = ?, last_error = ? WHERE id = ?", (SKIPPED, reason, clip_id))

    def mark_held(self, clip_id: int, error: str) -> None:
        self._run("UPDATE clips SET status = ?, last_error = ? WHERE id = ?", (HELD, error, clip_id))

    def held_clips(self, limit: int = 5) -> list[Clip]:
        return self._all(
            "SELECT * FROM clips WHERE status = ? AND deleted_at IS NULL ORDER BY started_at, id LIMIT ?", (HELD, limit)
        )

    def mark_deleted(self, clip_id: int, when: datetime) -> None:
        self._run("UPDATE clips SET deleted_at = ? WHERE id = ?", (_stamp(when), clip_id))

    def deletable_clips(self, older_than: datetime) -> list[Clip]:
        """Yang boleh dihapus karena umur: klip terkirim atau dilewati, dan berkas yang tidak terbaca atau hilang (BROKEN)."""
        return self._all(
            "SELECT * FROM clips WHERE status IN (?, ?, ?) AND deleted_at IS NULL AND started_at < ? "
            "ORDER BY started_at, id",
            (SENT, BROKEN, SKIPPED, _stamp(older_than)),
        )

    def oldest_sent(self, limit: int = 10) -> list[Clip]:
        return self._all(
            "SELECT * FROM clips WHERE status = ? AND deleted_at IS NULL ORDER BY started_at, id LIMIT ?", (SENT, limit)
        )

    def oldest_deletable(self, limit: int = 10) -> list[Clip]:
        """Klip terkirim atau dilewati yang belum dihapus, terlama dulu: calon hapus saat ruang disk kurang."""
        return self._all(
            "SELECT * FROM clips WHERE status IN (?, ?) AND deleted_at IS NULL ORDER BY started_at, id LIMIT ?",
            (SENT, SKIPPED, limit),
        )

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT status, COUNT(*) AS total FROM clips GROUP BY status").fetchall()
        return {row["status"]: row["total"] for row in rows}

    def get_value(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_value(self, key: str, value: str) -> None:
        self._run(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value)
        )

    def delete_value(self, key: str) -> None:
        self._run("DELETE FROM kv WHERE key = ?", (key,))

    def add_event(
        self, camera: str, label: str, started_at: datetime, score: float, photo: Path | None = None
    ) -> Event:
        key = self._key(photo) if photo is not None else None
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO events (camera, label, started_at, last_seen_at, score, photo) VALUES (?, ?, ?, ?, ?, ?)",
                (camera, label, _stamp(started_at), _stamp(started_at), score, key),
            )
            row = self._db.execute("SELECT * FROM events WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _event(row, self._base)

    def touch_event(
        self, event_id: int, seen_at: datetime, score: float | None = None, photo: Path | None = None
    ) -> None:
        """Catat bahwa kejadian masih terlihat. Skor dan foto hanya diganti bila diberikan."""
        key = self._key(photo) if photo is not None else None
        self._run(
            "UPDATE events SET last_seen_at = ?, score = COALESCE(?, score), photo = COALESCE(?, photo) WHERE id = ?",
            (_stamp(seen_at), score, key, event_id),
        )

    def end_event(self, event_id: int, ended_at: datetime) -> None:
        self._run("UPDATE events SET ended_at = ? WHERE id = ?", (_stamp(ended_at), event_id))

    def end_open_events(self) -> int:
        """Tutup kejadian yang tertinggal terbuka (misalnya program mati mendadak) pada waktu terakhir terlihat."""
        with self._lock:
            return self._db.execute("UPDATE events SET ended_at = last_seen_at WHERE ended_at IS NULL").rowcount

    def get_event(self, event_id: int) -> Event | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return _event(row, self._base) if row else None

    def events_between(
        self, start: datetime, end: datetime, camera: str | None = None, limit: int = 200
    ) -> list[Event]:
        """Kejadian yang mulai pada rentang [start, end), terbaru dulu."""
        query = "SELECT * FROM events WHERE started_at >= ? AND started_at < ?"
        params: tuple = (_stamp(start), _stamp(end))
        if camera is not None:
            query += " AND camera = ?"
            params += (camera,)
        with self._lock:
            rows = self._db.execute(query + " ORDER BY started_at DESC, id DESC LIMIT ?", params + (limit,)).fetchall()
        return [_event(row, self._base) for row in rows]

    def purge_events(self, older_than: datetime) -> list[Path]:
        """Buang kejadian selesai yang mulai sebelum older_than. Mengembalikan jalur foto yang perlu ikut dihapus."""
        condition = "ended_at IS NOT NULL AND started_at < ?"
        with self._lock:
            rows = self._db.execute(f"SELECT photo FROM events WHERE {condition}", (_stamp(older_than),)).fetchall()
            self._db.execute(f"DELETE FROM events WHERE {condition}", (_stamp(older_than),))
        return [self._base / row["photo"] for row in rows if row["photo"]]

    def events_overlapping(self, camera: str, start: datetime, end: datetime) -> list[Event]:
        """Kejadian kamera itu yang bertumpuk dengan [start, end]: mulai sebelum end dan belum selesai atau selesai sesudah start."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE camera = ? AND started_at < ? AND (ended_at IS NULL OR ended_at >= ?) "
                "ORDER BY started_at, id",
                (camera, _stamp(end), _stamp(start)),
            ).fetchall()
        return [_event(row, self._base) for row in rows]

    def events_in(self, start: datetime, end: datetime, limit: int = 5000) -> list[Event]:
        """Kejadian yang mulai pada rentang [start, end), terlama dulu."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE started_at >= ? AND started_at < ? ORDER BY started_at, id LIMIT ?",
                (_stamp(start), _stamp(end), limit),
            ).fetchall()
        return [_event(row, self._base) for row in rows]

    def clips_around(self, camera: str, start: datetime, end: datetime) -> list[Clip]:
        """Klip kamera itu yang bisa memuat sesuatu pada [start, end): belum dihapus, tidak rusak, urut waktu mulai."""
        earliest = start - timedelta(seconds=MAX_CLIP_SECONDS)
        return self._all(
            "SELECT * FROM clips WHERE camera = ? AND deleted_at IS NULL AND status != ? "
            "AND started_at < ? AND started_at >= ? ORDER BY started_at, id",
            (camera, BROKEN, _stamp(end), _stamp(earliest)),
        )

    def count_events_by_label(self, start: datetime, end: datetime, camera: str | None = None) -> dict[str, int]:
        """Jumlah kejadian (bukan kendaraan unik) per kelas yang mulai pada [start, end)."""
        query = "SELECT label, COUNT(*) AS total FROM events WHERE started_at >= ? AND started_at < ?"
        params: tuple = (_stamp(start), _stamp(end))
        if camera is not None:
            query += " AND camera = ?"
            params += (camera,)
        with self._lock:
            rows = self._db.execute(query + " GROUP BY label ORDER BY total DESC, label", params).fetchall()
        return {row["label"]: row["total"] for row in rows}

    def add_outbox(self, kind: str, chat: int, text: str, created_at: datetime, photo: Path | None = None) -> OutboxItem:
        key = self._key(photo) if photo is not None else None
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO outbox (kind, chat, text, photo, created_at, next_at) VALUES (?, ?, ?, ?, ?, ?)",
                (kind, chat, text, key, _stamp(created_at), _stamp(created_at)),
            )
            row = self._db.execute("SELECT * FROM outbox WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _outbox(row, self._base)

    def due_outbox(self, now: datetime, limit: int = 20) -> list[OutboxItem]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM outbox WHERE next_at <= ? ORDER BY id LIMIT ?", (_stamp(now), limit)
            ).fetchall()
        return [_outbox(row, self._base) for row in rows]

    def outbox_size(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def delay_outbox(self, item_id: int, next_at: datetime, count: bool = True) -> None:
        self._run(
            "UPDATE outbox SET attempts = attempts + ?, next_at = ? WHERE id = ?",
            (1 if count else 0, _stamp(next_at), item_id),
        )

    def drop_outbox(self, item_id: int) -> None:
        self._run("DELETE FROM outbox WHERE id = ?", (item_id,))
