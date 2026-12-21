"""Pengunggah: kirim klip ke Telegram berurutan dari yang tertua, bersihkan berkas lama, jaga ruang disk."""
from __future__ import annotations

import logging
import math
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Mapping

from .errors import KitError
from .probe import ProbeError, StreamInfo, probe
from .sender import SendError
from .store import Clip, Store
from .tools import find_ffmpeg

# 49 MB hitungan desimal: aman baik bila Telegram menghitung 50 MB sebagai 50.000.000 maupun 52.428.800 byte.
TELEGRAM_LIMIT_BYTES = 49 * 1000 * 1000
NETWORK_PAUSES = (5, 15, 30, 60, 120, 300)
CONFIG_PAUSE = 300
MAX_OTHER_ATTEMPTS = 5
HELD_RETRY_SECONDS = 3600
MAX_PARTS = 16
DISK_NOTICE_HOURS = 6
GIGABYTE = 1024**3
MONTHS = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
# Keputusan pemilihan klip pada mode_unggah = kejadian (lihat upload_policy.EventUploadPolicy).
SEND = "kirim"
SKIP = "lewati"
WAIT = "tunggu"
DISK_CANDIDATES = 500
LOG = logging.getLogger("cctvai.uploader")


def caption_for(camera_name: str, started_at: datetime, part: int = 0, total: int = 1) -> str:
    stamp = f"{started_at.day} {MONTHS[started_at.month - 1]} {started_at.year} {started_at:%H:%M:%S}"
    text = f"{camera_name} | {stamp}"
    return f"{text} | bagian {part}/{total}" if total > 1 else text


def split_clip(
    path: Path, parts: int, out_dir: Path, ffmpeg: str | None = None, probe_fn: Callable[..., StreamInfo] = probe
) -> list[Path]:
    """Belah satu klip menjadi beberapa bagian tanpa mengubah gambar. Mengembalikan berkas bagian, berurutan."""
    info = probe_fn(str(path))
    if not info.duration:
        raise KitError(f"Lama klip {path.name} tidak terbaca, jadi tidak bisa dibelah.")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    command = [ffmpeg or find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(path)]
    command += ["-map", "0", "-c", "copy"]
    if info.video_codec == "hevc":
        command += ["-tag:v", "hvc1"]
    command += ["-f", "segment", "-segment_time", f"{info.duration / parts:.3f}", "-segment_format", "mp4"]
    command += ["-segment_format_options", "movflags=+faststart", "-reset_timestamps", "1"]
    command.append(str(out_dir / "bagian-%02d.mp4"))
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if result.returncode != 0:
        raise KitError(f"Gagal membelah klip {path.name}: {result.stderr.strip()[-200:]}")
    return sorted(out_dir.glob("bagian-*.mp4"))


@dataclass
class RoundReport:
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    deleted: int = 0
    blocked: str | None = None


class Uploader:
    """Mesin unggah. Panggil run_once() berulang; tiap panggilan mengirim paling banyak `batch` klip."""

    def __init__(
        self,
        store: Store,
        sender,
        chat_id: int,
        camera_names: Mapping[str, str],
        data_dir: Path,
        keep_hours: int = 24,
        min_free_gb: float = 5.0,
        notify_chat: int | None = None,
        limit_bytes: int = TELEGRAM_LIMIT_BYTES,
        batch: int = 5,
        splitter: Callable[[Path, int, Path], list[Path]] = split_clip,
        probe_fn: Callable[..., StreamInfo] = probe,
        clock: Callable[[], datetime] = datetime.now,
        free_bytes: Callable[[Path], int] | None = None,
        notify_fn: Callable[[str], bool] | None = None,
        choose: Callable[[Clip], str] | None = None,
        hold: Callable[[Clip], bool] | None = None,
    ) -> None:
        self._store = store
        self._sender = sender
        self._chat_id = chat_id
        self._camera_names = dict(camera_names)
        self._data_dir = data_dir
        self._keep_hours = keep_hours
        self._min_free_gb = min_free_gb
        self._notify_chat = notify_chat
        self._limit = limit_bytes
        self._batch = batch
        self._splitter = splitter
        self._probe = probe_fn
        self._clock = clock
        self._notify_fn = notify_fn
        self._choose = choose
        self._hold = hold
        self._free = free_bytes or (lambda folder: shutil.disk_usage(folder).free)
        self._resume_at: datetime | None = None
        self._held_retry_at: datetime | None = None
        self._network_failures = 0
        # Ingatan di memori untuk saat catatan gagal ditulis (disk penuh, catatan terkunci): yang sudah terkirim atau
        # sudah diperingatkan tidak boleh diulang hanya karena catatannya belum tertulis.
        self._unrecorded: dict[int, datetime] = {}
        self._parts_done: dict[int, int] = {}
        self._warned_at: datetime | None = None
        self.blocked_reason: str | None = None
        # True bila ruang disk di bawah batas dan tidak ada lagi klip terkirim yang bisa dihapus. Saat itu perekaman
        # harus dijeda (lihat supervisor), karena klip yang belum terkirim tidak pernah dihapus.
        self.disk_low = False

    def run_once(self) -> RoundReport:
        """Satu putaran: kirim yang menunggu, hapus yang lewat masa simpan, lalu jaga ruang disk."""
        report = RoundReport()
        try:
            self._send_pending(report)
        finally:
            # Bersih-bersih dan penjaga disk tetap jalan walau pengiriman gagal tak terduga, supaya disk yang penuh
            # tetap bisa dilegakan.
            report.deleted += self._cleanup()
            report.deleted += self._guard_disk()
        report.blocked = self.blocked_reason
        return report

    def notify(self, text: str) -> bool:
        """Kirim pemberitahuan teks ke pemilik. Gagal kirim hanya dicatat, tidak menghentikan program."""
        if self._notify_fn is not None:
            return self._notify_fn(text)
        if self._notify_chat is None:
            return False
        try:
            self._sender.send_message(self._notify_chat, text)
        except SendError as exc:
            LOG.warning("Pemberitahuan ke Telegram belum terkirim: %s", exc)
            return False
        return True

    def _send_pending(self, report: RoundReport) -> None:
        if self._resume_at is not None and self._clock() < self._resume_at:
            return
        room = self._batch
        for clip in self._store.pending_clips(limit=self._batch):
            if self._choose is not None and clip.id not in self._unrecorded:
                decision = self._choose(clip)
                if decision == WAIT:
                    return
                if decision == SKIP:
                    self._store.mark_skipped(clip.id, "Tidak ada kejadian di klip ini (mode_unggah = kejadian).")
                    LOG.info("Klip dilewati, tidak ada kejadian: %s", clip.path.name)
                    report.skipped += 1
                    continue
            try:
                self._deliver(clip)
            except SendError as exc:
                report.failed += 1
                self._after_failure(clip, exc)
                return
            self._record_sent(clip, report)
            room -= 1
        self._retry_held(report, room)

    def _deliver(self, clip: Clip) -> None:
        """Kirim satu klip, kecuali klip itu sudah terkirim di putaran lalu dan hanya catatannya yang belum tertulis."""
        if clip.id in self._unrecorded:
            return
        self._send_clip(clip)
        self._unrecorded[clip.id] = self._clock()

    def _record_sent(self, clip: Clip, report: RoundReport) -> None:
        self._store.mark_sent(clip.id, self._unrecorded.get(clip.id) or self._clock())
        self._unrecorded.pop(clip.id, None)
        self._resume_at = None
        self._network_failures = 0
        self.blocked_reason = None
        report.sent += 1
        LOG.info("Terkirim ke Telegram: %s %s", self._camera_names.get(clip.camera, clip.camera), clip.path.name)

    def _retry_held(self, report: RoundReport, room: int) -> None:
        """Klip yang ditahan dicoba lagi saat antrean klip baru sudah habis. Selama berhasil diteruskan; gagal berarti tunggu lagi."""
        if room <= 0 or (self._held_retry_at is not None and self._clock() < self._held_retry_at):
            return
        for clip in self._store.held_clips(limit=room):
            try:
                self._deliver(clip)
            except SendError as exc:
                report.failed += 1
                if exc.kind == "missing":
                    self._store.mark_broken(clip.id, str(exc))
                    self._discard_parts(clip)
                    continue
                self._store.mark_held(clip.id, str(exc))
                self._held_retry_at = self._clock() + timedelta(seconds=HELD_RETRY_SECONDS)
                LOG.warning("Klip %s yang ditahan masih belum bisa dikirim: %s", clip.path.name, exc)
                return
            self._record_sent(clip, report)

    def _send_clip(self, clip: Clip) -> None:
        name = self._camera_names.get(clip.camera, clip.camera)
        try:
            size = clip.path.stat().st_size
        except FileNotFoundError:
            raise SendError("missing", f"Berkas klip {clip.path.name} sudah tidak ada di komputer.") from None
        except OSError as exc:
            raise SendError("other", f"Berkas klip {clip.path.name} belum bisa dibaca ({exc.strerror or exc}).") from None
        if size <= self._limit:
            self._send_file(clip.path, caption_for(name, clip.started_at))
            return
        parts = self._parts_for(clip, size)
        key = f"parts_sent:{clip.id}"
        done = max(int(self._store.get_value(key, "0") or 0), self._parts_done.get(clip.id, 0))
        for index, part in enumerate(parts, start=1):
            if index <= done:
                continue
            self._send_file(part, caption_for(name, clip.started_at, index, len(parts)))
            self._parts_done[clip.id] = index
            self._store.set_value(key, str(index))
        self._discard_parts(clip)

    def _send_file(self, path: Path, caption: str) -> None:
        try:
            info = self._probe(str(path))
        except ProbeError as exc:
            if exc.transient:
                raise SendError("other", f"Klip {path.name} belum bisa dibaca saat ini. {exc}") from None
            raise SendError("missing", f"Klip {path.name} tidak bisa dibaca. {exc}") from None
        duration = int(round(info.duration)) if info.duration else None
        self._sender.send_video(self._chat_id, path, caption, duration=duration, width=info.width, height=info.height)

    def _parts_dir(self, clip: Clip) -> Path:
        return self._data_dir / "bagian" / str(clip.id)

    def _discard_parts(self, clip: Clip) -> None:
        self._store.delete_value(f"parts_sent:{clip.id}")
        self._parts_done.pop(clip.id, None)
        shutil.rmtree(self._parts_dir(clip), ignore_errors=True)

    def _parts_for(self, clip: Clip, size: int) -> list[Path]:
        """Bagian klip yang masing-masing muat di batas Telegram. Hasil belah yang sudah jadi dipakai lagi."""
        folder = self._parts_dir(clip)
        marker = folder / "selesai"
        if marker.is_file():
            ready = sorted(folder.glob("bagian-*.mp4"))
            if ready:
                return ready
        self._store.delete_value(f"parts_sent:{clip.id}")
        self._parts_done.pop(clip.id, None)
        count = max(2, math.ceil(size / (self._limit * 0.85)))
        while count <= MAX_PARTS:
            try:
                parts = self._splitter(clip.path, count, folder)
            except KitError as exc:
                raise SendError("other", str(exc)) from None
            if not parts:
                raise SendError("other", f"Klip {clip.path.name} gagal dibelah.")
            if all(part.stat().st_size <= self._limit for part in parts):
                marker.write_text("selesai\n", encoding="utf-8")
                return parts
            count *= 2
        raise SendError("too_large", f"Klip {clip.path.name} terlalu besar untuk Telegram walau sudah dibelah.")

    def _after_failure(self, clip: Clip, exc: SendError) -> None:
        if exc.kind == "missing":
            self._store.mark_broken(clip.id, str(exc))
            self._discard_parts(clip)
            LOG.warning("Klip dilewati: %s", exc)
            return
        if exc.kind in ("token", "chat"):
            pause: float = CONFIG_PAUSE
            self._store.mark_failed(clip.id, str(exc), count=False)
        elif exc.kind == "flood":
            pause = (exc.retry_after or 30) + 1
            self._store.mark_failed(clip.id, str(exc), count=False)
        elif exc.kind == "network":
            pause = NETWORK_PAUSES[min(self._network_failures, len(NETWORK_PAUSES) - 1)]
            self._network_failures += 1
            self._store.mark_failed(clip.id, str(exc), count=False)
        else:
            attempts = clip.attempts + 1
            self._store.mark_failed(clip.id, str(exc))
            if attempts >= MAX_OTHER_ATTEMPTS:
                # Klipnya utuh, jadi tidak dicap rusak: ditahan (tidak pernah dihapus karena umur) dan dicoba lagi nanti.
                self._store.mark_held(clip.id, f"Tidak bisa dikirim setelah {attempts} kali coba: {exc}")
                self._discard_parts(clip)
                self._held_retry_at = self._clock() + timedelta(seconds=HELD_RETRY_SECONDS)
                self.blocked_reason = None
                LOG.error(
                    "Klip %s tidak bisa dikirim setelah %s kali coba dan ditahan dulu: %s", clip.path.name, attempts, exc
                )
                name = self._camera_names.get(clip.camera, clip.camera)
                self.notify(
                    f"Klip {clip.path.name} dari {name} tidak bisa dikirim ke Telegram setelah {attempts} kali coba, "
                    "jadi dilewati dulu. Berkasnya tetap disimpan di komputer CCTV dan dicoba lagi nanti."
                )
                return
            pause = NETWORK_PAUSES[min(attempts - 1, len(NETWORK_PAUSES) - 1)]
        self._resume_at = self._clock() + timedelta(seconds=pause)
        self.blocked_reason = f"{exc} Dicoba lagi dalam {int(pause)} detik; klip tetap disimpan."
        LOG.warning("Klip %s belum terkirim. %s", clip.path.name, self.blocked_reason)

    def _remove(self, clip: Clip, now: datetime) -> bool:
        try:
            clip.path.unlink(missing_ok=True)
        except OSError as exc:
            LOG.warning("Klip lama %s belum bisa dihapus: %s", clip.path.name, exc)
            return False
        self._discard_parts(clip)
        self._store.mark_deleted(clip.id, now)
        return True

    def _cleanup(self) -> int:
        """Hapus klip terkirim (atau berkas yang tidak terbaca) yang sudah lewat masa simpan. Klip yang ditahan tidak."""
        now = self._clock()
        expired = self._store.deletable_clips(now - timedelta(hours=self._keep_hours))
        return sum(1 for clip in expired if not self._held(clip) and self._remove(clip, now))

    def _held(self, clip: Clip) -> bool:
        """Klip yang masih ditahan karena berisi kejadian yang belum masuk rekap terjadwal."""
        return self._hold is not None and self._hold(clip)

    def _guard_disk(self) -> int:
        """Bila ruang disk di bawah batas: hapus klip terkirim atau dilewati yang tertua dulu. Klip belum terkirim tidak disentuh."""
        floor = self._min_free_gb * GIGABYTE
        if self._free(self._data_dir) >= floor:
            self.disk_low = False
            return 0
        now = self._clock()
        removed = 0
        warned = False
        # Putaran pertama melewati klip yang ditahan untuk rekap; putaran kedua baru menghapusnya bila ruang masih kurang.
        for include_held in (False, True):
            while self._free(self._data_dir) < floor:
                progressed = False
                for clip in self._store.oldest_deletable(limit=DISK_CANDIDATES):
                    if self._held(clip) != include_held:
                        continue
                    if include_held and not warned:
                        LOG.warning("Ruang disk kurang: klip berisi kejadian dihapus sebelum rekap karena ruang disk kurang.")
                        warned = True
                    if self._remove(clip, now):
                        removed += 1
                        progressed = True
                    if self._free(self._data_dir) >= floor:
                        break
                if not progressed:
                    break
        was_low = self.disk_low
        self.disk_low = self._free(self._data_dir) < floor
        # Saat perekaman baru mulai dijeda, pemilik dikabari saat itu juga walau peringatan disk baru saja dikirim.
        self._warn_disk(removed, now, force=self.disk_low and not was_low)
        return removed

    def _warn_disk(self, removed: int, now: datetime, force: bool = False) -> None:
        stored = self._store.get_value("disk_warned_at")
        last = max(filter(None, (datetime.fromisoformat(stored) if stored else None, self._warned_at)), default=None)
        if not force and last is not None and now - last < timedelta(hours=DISK_NOTICE_HOURS):
            return
        free_gb = self._free(self._data_dir) / GIGABYTE
        text = f"Ruang disk komputer CCTV hampir penuh (sisa {free_gb:.1f} GB, batas {self._min_free_gb:g} GB). "
        if removed:
            text += f"{removed} klip yang sudah terkirim atau dilewati dan paling lama dihapus lebih dulu. "
        if self.disk_low:
            lead = "Itu belum cukup" if removed else "Saat ini tidak ada klip terkirim yang bisa dihapus"
            text += f"{lead}, jadi perekaman dijeda supaya disk tidak penuh. Kosongkan ruang disk, nanti perekaman lanjut sendiri. "
        text += "Klip yang belum terkirim tidak dihapus."
        LOG.warning(text)
        delivered = self.notify(text)
        # Bila pesan belum terkirim (misalnya internet putus), coba lagi 10 menit kemudian, bukan 6 jam kemudian.
        stamp = now if delivered else now - timedelta(hours=DISK_NOTICE_HOURS) + timedelta(minutes=10)
        self._warned_at = stamp
        self._store.set_value("disk_warned_at", stamp.isoformat(timespec="seconds"))
