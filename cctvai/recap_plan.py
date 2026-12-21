"""Rencana rekap harian: memilih sorotan dan menulis ringkasan. Murni hitungan, tanpa berkas, jaringan, atau jam sistem."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from .store import Event

MIN_SECONDS = 4.0
MAX_SECONDS = 6.0
LEAD_SECONDS = 1.0
NO_EVENTS = "Tidak ada kejadian penting hari ini."
MONTHS = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
PERSON = "orang"
_FIRST_LABELS = (PERSON, "mobil", "motor")
_FOOTNOTE = "Hitungan di atas adalah jumlah kejadian, bukan jumlah orang atau kendaraan yang berbeda."


@dataclass(frozen=True)
class Highlight:
    """Satu sorotan: potongan video dari `start` selama `seconds` detik untuk satu kejadian."""

    event_id: int
    camera: str
    label: str
    start: datetime
    seconds: float
    closed: bool
    score: float


def event_end(event: Event) -> datetime:
    """Akhir kejadian; kejadian yang masih berlangsung memakai terakhir terlihat."""
    return event.ended_at if event.ended_at is not None else event.last_seen_at


def _closed(moment: datetime, closed_hours: tuple[int, int] | None) -> bool:
    """Jam tutup dalam menit sejak tengah malam: mulai < selesai = [mulai, selesai), mulai > selesai = lewat tengah malam."""
    if closed_hours is None:
        return False
    start, end = closed_hours
    minute = moment.hour * 60 + moment.minute + moment.second / 60
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _highlight(event: Event, closed_hours: tuple[int, int] | None) -> Highlight:
    length = (event_end(event) - event.started_at).total_seconds() + 2.0
    return Highlight(
        event_id=event.id,
        camera=event.camera,
        label=event.label,
        start=event.started_at - timedelta(seconds=LEAD_SECONDS),
        seconds=min(MAX_SECONDS, max(MIN_SECONDS, length)),
        closed=_closed(event.started_at, closed_hours),
        score=event.score,
    )


def _overlaps(item: Highlight, taken: Sequence[Highlight]) -> bool:
    end = item.start + timedelta(seconds=item.seconds)
    return any(
        other.camera == item.camera and item.start < other.start + timedelta(seconds=other.seconds) and other.start < end
        for other in taken
    )


def _spread(group: list[Highlight], taken: Sequence[Highlight], budget: float) -> list[Highlight]:
    """Pilih sorotan satu kelompok yang tersebar merata dalam anggaran `budget` detik."""
    group = sorted(group, key=lambda item: (item.start, item.event_id))
    slots = min(len(group), int(budget // MIN_SECONDS))
    while slots > 0:
        count = len(group)
        bins = [group[index * count // slots:(index + 1) * count // slots] for index in range(slots)]
        chosen: list[Highlight] = []
        for part in bins:
            for item in sorted(part, key=lambda candidate: (-candidate.score, candidate.start, candidate.event_id)):
                if not _overlaps(item, [*taken, *chosen]):
                    chosen.append(item)
                    break
        if sum(item.seconds for item in chosen) <= budget:
            return chosen
        slots -= 1
    return []


def choose_highlights(events: Sequence[Event], closed_hours: tuple[int, int] | None, max_seconds: int) -> list[Highlight]:
    """Pilih sorotan rekap, urut menurut waktu.

    Algoritma sebaran:
    1. Tiga kelompok menurut prioritas: orang di jam tutup, orang lain, kelas lain.
    2. Tiap kelompok, urut waktu, dibagi menjadi N potongan berjumlah kejadian sama (N = sisa anggaran dibagi
       4 detik, paling banyak jumlah kejadian), sehingga jam sibuk mendapat lebih banyak sorotan. Dari tiap potongan diambil skor tertinggi
       yang tidak bertumpuk di kamera yang sama dengan sorotan terpilih.
    3. Bila jumlah detik hasilnya melewati sisa anggaran, N dikurangi satu dan dihitung ulang, sehingga
       pemotongan tidak menghabiskan bagian akhir hari saja.
    4. Kelompok berikutnya hanya memakai sisa anggaran. Hasil akhir diurutkan menurut waktu mulai.
    """
    groups: list[list[Highlight]] = [[], [], []]
    for event in events:
        item = _highlight(event, closed_hours)
        if event.label == PERSON and item.closed:
            groups[0].append(item)
        elif event.label == PERSON:
            groups[1].append(item)
        else:
            groups[2].append(item)
    taken: list[Highlight] = []
    budget = float(max_seconds)
    for group in groups:
        if not group or budget < MIN_SECONDS:
            continue
        chosen = _spread(group, taken, budget)
        taken.extend(chosen)
        budget -= sum(item.seconds for item in chosen)
    return sorted(taken, key=lambda item: (item.start, item.event_id))


def stamp(moment: datetime) -> str:
    """Contoh: 19 Des 2026 23:14:05."""
    return f"{moment.day} {MONTHS[moment.month - 1]} {moment.year} {moment:%H:%M:%S}"


def _short(moment: datetime) -> str:
    return f"{moment.day} {MONTHS[moment.month - 1]} {moment:%H:%M}"


def _counts(labels: Counter) -> str:
    ordered = [name for name in _FIRST_LABELS if name in labels]
    ordered += sorted(name for name in labels if name not in _FIRST_LABELS)
    return ", ".join(f"{name} {labels[name]}" for name in ordered)


def summarize(events: Sequence[Event], closed_hours: tuple[int, int] | None, since: datetime, until: datetime) -> str:
    """Ringkasan teks rekap (ASCII, baris dipisah newline)."""
    lines = [f"Rekap CCTV {_short(since)} sampai {_short(until)}"]
    if not events:
        lines.append(NO_EVENTS)
        return "\n".join(lines)
    labels = Counter(event.label for event in events)
    lines.append(f"Kejadian: {_counts(labels)}.")
    people = [event.started_at for event in events if event.label == PERSON]
    if people:
        lines.append(f"Orang pertama terlihat {min(people):%H:%M}, terakhir {max(people):%H:%M}.")
    hours = Counter(event.started_at.hour for event in events)
    top = max(hours.values())
    busiest = min(hour for hour, count in hours.items() if count == top)
    lines.append(f"Jam tersibuk: {busiest:02d}:00-{(busiest + 1) % 24:02d}:00 ({top} kejadian).")
    if closed_hours is not None:
        window = f"{_clock(closed_hours[0])}-{_clock(closed_hours[1])}"
        inside = Counter(event.label for event in events if _closed(event.started_at, closed_hours))
        if inside:
            lines.append(f"Jam tutup {window}: {sum(inside.values())} kejadian ({_counts(inside)}).")
        else:
            lines.append(f"Jam tutup {window}: tidak ada kejadian.")
    lines.append(_FOOTNOTE)
    return "\n".join(lines)
