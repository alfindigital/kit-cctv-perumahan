"""Kebijakan unggah mode_unggah = kejadian: klip tanpa kejadian dilewati, klip berisi kejadian ditahan sampai rekap."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Mapping

from .detect_loop import CameraStatus
from .store import Clip, Store
from .uploader import SEND, SKIP, WAIT

# Beri waktu deteksi menulis kejadian terakhir sebelum klip diputuskan; sesudah batas ini klip dikirim saja (cadangan aman).
SETTLE_SECONDS = 20.0
GIVE_UP_SECONDS = 120.0


class EventUploadPolicy:
    """choose() memutuskan kirim, lewati, atau tunggu; hold() menyatakan klip tidak boleh dihapus karena umur."""

    def __init__(
        self,
        store: Store,
        clip_seconds: int,
        detection_status: Callable[[], Mapping[str, CameraStatus]] | None,
        recap_since: Callable[[datetime], datetime],
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._store = store
        self._clip_seconds = clip_seconds
        self._detection_status = detection_status
        self._recap_since = recap_since
        self._clock = clock
        self._final_status: dict[str, CameraStatus] | None = None

    def _clip_end(self, clip: Clip) -> datetime:
        return clip.started_at + timedelta(seconds=clip.duration or self._clip_seconds)

    def detection_stopped(self, last_status: Mapping[str, CameraStatus]) -> None:
        """Deteksi berhenti karena jalan ditutup: klip sisa diputuskan dari kejadian yang sudah tercatat, tanpa menunggu.

        Klip kamera yang tidak punya status deteksi, atau yang deteksinya tidak memeriksa gambar sampai SETTLE_SECONDS
        sebelum akhir klip, tetap dikirim (cadangan aman, Ruling 15).
        """
        self._final_status = dict(last_status)

    def choose(self, clip: Clip) -> str:
        end = self._clip_end(clip)
        if self._final_status is not None:
            final = self._final_status.get(clip.camera)
            if final is None or self._store.events_overlapping(clip.camera, clip.started_at, end):
                return SEND
            # Detik-detik terakhir sebelum jalan berhenti memang tidak sempat diperiksa (Ruling 51), tetapi deteksi yang
            # buta atau jauh tertinggal dari akhir klip tidak boleh membuat klip dilewati.
            seen = final.last_frame_at is not None and final.last_frame_at >= end.timestamp() - SETTLE_SECONDS
            return SKIP if seen else SEND
        now = self._clock()
        # Tanpa deteksi untuk kamera ini tidak ada yang ditunggu: kirim (cadangan aman).
        if self._detection_status is None:
            return SEND
        status = self._detection_status().get(clip.camera)
        if status is None:
            return SEND
        if now < end + timedelta(seconds=SETTLE_SECONDS):
            return WAIT
        reached = status.last_frame_at is not None and status.last_frame_at >= end.timestamp()
        if not reached:
            # Deteksi belum memeriksa gambar sesudah akhir klip. Bila deteksi mati, klip tetap dikirim setelah batas ini.
            return SEND if now >= end + timedelta(seconds=GIVE_UP_SECONDS) else WAIT
        return SEND if self._store.events_overlapping(clip.camera, clip.started_at, end) else SKIP

    def hold(self, clip: Clip) -> bool:
        since = self._recap_since(self._clock())
        events = self._store.events_overlapping(clip.camera, clip.started_at, self._clip_end(clip))
        return any(event.started_at >= since for event in events)
