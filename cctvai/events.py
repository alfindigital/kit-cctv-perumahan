"""Mengubah deteksi per gambar menjadi kejadian: mulai, terlihat lebih jelas, masih terlihat, selesai."""
from __future__ import annotations

import logging
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .store import Event, Store
from .vision import Detection

LOG = logging.getLogger(__name__)
START = "mulai"
BETTER = "lebih-jelas"
SEEN = "terlihat"
END = "selesai"
# Kejadian mulai bila kelasnya terlihat di NEEDED dari WINDOW gambar terakhir, dan selesai setelah QUIET_SECONDS sepi.
WINDOW = 3
NEEDED = 2
QUIET_SECONDS = 10.0
# Selama kejadian berlangsung, catatan "masih terlihat" ditulis paling sering sekian detik sekali.
SEEN_WRITE_SECONDS = 5.0
KEEP_DAYS = 30
PHOTO_FOLDER = "kejadian"


@dataclass(frozen=True)
class Change:
    kind: str
    label: str
    # Detik seperti time.time(). Untuk mulai: saat pertama terlihat. Untuk selesai: saat terakhir terlihat.
    at: float
    # Skor tertinggi kejadian ini sampai saat itu.
    score: float


def best_scores(detections: Iterable[Detection], labels: Sequence[str]) -> dict[str, float]:
    """Skor tertinggi tiap kelas yang dicari pada satu gambar. Kelas lain (misalnya hewan) tidak ikut."""
    scores: dict[str, float] = {}
    for item in detections:
        if item.label in labels and item.score > scores.get(item.label, 0.0):
            scores[item.label] = item.score
    return scores


class _Track:
    def __init__(self, window: int) -> None:
        # Gambar-gambar terakhir: (waktu, skor) dengan skor None bila kelasnya tidak terlihat.
        self.recent: deque[tuple[float, float | None]] = deque(maxlen=window)
        self.open = False
        self.best = 0.0
        self.last_seen = 0.0


class EventTracker:
    """Hitungan murni untuk satu kamera: tidak menyentuh berkas, catatan, maupun jam."""

    def __init__(
        self, labels: Sequence[str], window: int = WINDOW, needed: int = NEEDED, quiet_seconds: float = QUIET_SECONDS
    ) -> None:
        self._needed = needed
        self._quiet = quiet_seconds
        self._tracks = {label: _Track(window) for label in labels}

    def update(self, now: float, scores: Mapping[str, float]) -> list[Change]:
        """Satu gambar baru. scores: skor tertinggi tiap kelas yang terlihat di gambar itu."""
        changes: list[Change] = []
        for label, track in self._tracks.items():
            score = scores.get(label)
            if track.open:
                if score is None:
                    changes += self._expire(label, track, now)
                    continue
                track.last_seen = now
                if score > track.best:
                    track.best = score
                    changes.append(Change(BETTER, label, now, score))
                else:
                    changes.append(Change(SEEN, label, now, track.best))
                continue
            # Gambar yang sudah terlalu lama (misalnya sebelum kamera putus) tidak ikut dihitung.
            while track.recent and now - track.recent[0][0] > self._quiet:
                track.recent.popleft()
            track.recent.append((now, score))
            hits = [(at, value) for at, value in track.recent if value is not None]
            if len(hits) >= self._needed:
                track.open, track.last_seen = True, now
                track.best = max(value for _, value in hits)
                track.recent.clear()
                changes.append(Change(START, label, hits[0][0], track.best))
        return changes

    def tick(self, now: float) -> list[Change]:
        """Dipanggil saat tidak ada gambar baru, supaya kejadian tetap ditutup walau kamera putus."""
        changes: list[Change] = []
        for label, track in self._tracks.items():
            if track.open:
                changes += self._expire(label, track, now)
        return changes

    def close(self) -> list[Change]:
        """Akhiri semua kejadian yang masih berlangsung (dipakai saat program berhenti)."""
        changes = []
        for label, track in self._tracks.items():
            if track.open:
                track.open = False
                changes.append(Change(END, label, track.last_seen, track.best))
        return changes

    def _expire(self, label: str, track: _Track, now: float) -> list[Change]:
        if now - track.last_seen < self._quiet:
            return []
        track.open = False
        return [Change(END, label, track.last_seen, track.best)]


class EventLog:
    """Menulis perubahan kejadian satu kamera ke catatan dan menyimpan foto terbaiknya."""

    def __init__(self, store: Store, data_dir: Path, camera: str) -> None:
        self._store = store
        self._data_dir = data_dir
        self._camera = camera
        # Per kelas: nomor kejadian yang sedang berlangsung, jalur fotonya, dan kapan terakhir ditulis.
        self._open: dict[str, tuple[int, Path | None, float]] = {}
        self._photo_warned = False

    def apply(self, changes: Sequence[Change], photo: bytes | None) -> list[tuple[Change, Event]]:
        """Catat perubahan. photo: gambar JPEG saat ini. Hasil: kejadian yang baru mulai atau baru selesai."""
        done: list[tuple[Change, Event]] = []
        for change in changes:
            when = datetime.fromtimestamp(change.at)
            current = self._open.get(change.label)
            if change.kind == START:
                path = self._save(self._photo_path(change.label, when), photo)
                event = self._store.add_event(self._camera, change.label, when, change.score, photo=path)
                self._open[change.label] = (event.id, path, change.at)
                done.append((change, event))
            elif current is None:
                continue
            elif change.kind == BETTER:
                event_id, path, _ = current
                path = self._save(path or self._photo_path(change.label, when), photo) or path
                self._store.touch_event(event_id, when, score=change.score, photo=path)
                self._open[change.label] = (event_id, path, change.at)
            elif change.kind == SEEN:
                event_id, path, written = current
                if change.at - written >= SEEN_WRITE_SECONDS:
                    self._store.touch_event(event_id, when)
                    self._open[change.label] = (event_id, path, change.at)
            elif change.kind == END:
                event_id = current[0]
                del self._open[change.label]
                self._store.touch_event(event_id, when)
                self._store.end_event(event_id, when)
                event = self._store.get_event(event_id)
                if event is not None:
                    done.append((change, event))
        return done

    def _photo_path(self, label: str, when: datetime) -> Path:
        folder = self._data_dir / PHOTO_FOLDER / when.strftime("%Y-%m-%d")
        return folder / f"{self._camera}-{when.strftime('%H%M%S')}-{label}.jpg"

    def _save(self, path: Path, photo: bytes | None) -> Path | None:
        if photo is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Ditulis ke nama sementara lalu ditukar, supaya dashboard tidak pernah membaca foto setengah jadi.
            fresh = path.with_name(path.name + ".baru")
            fresh.write_bytes(photo)
            os.replace(fresh, path)
        except OSError as exc:
            if not self._photo_warned:
                self._photo_warned = True
                LOG.warning("Foto kejadian tidak bisa disimpan ke %s (%s). Kejadian tetap dicatat.", path.parent, exc)
            return None
        return path


def purge(store: Store, now: datetime, keep_days: int = KEEP_DAYS) -> int:
    """Buang kejadian selesai yang lebih tua dari keep_days hari beserta fotonya. Hasil: jumlah foto yang dihapus."""
    removed = 0
    folders = set()
    for path in store.purge_events(now - timedelta(days=keep_days)):
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
        folders.add(path.parent)
    for folder in folders:
        try:
            # Hanya folder tanggal yang sudah kosong yang ikut hilang.
            folder.rmdir()
        except OSError:
            pass
    return removed
