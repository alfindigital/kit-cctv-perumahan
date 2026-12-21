"""Mengukur kecepatan deteksi di komputer ini."""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

ENOUGH = "CUKUP"
TIGHT = "PAS-PASAN"
SHORT = "KURANG"
# Di bawah separuh kemampuan masih ada ruang untuk rekam, kirim, dan dashboard yang jalan bersamaan.
COMFORT_LOAD = 0.5


@dataclass(frozen=True)
class Measurement:
    runs: int
    # Nilai tengah waktu satu gambar, dan waktu yang tidak dilampaui 9 dari 10 gambar.
    median_ms: float
    slow_ms: float

    @property
    def fps(self) -> float:
        return 1000.0 / self.median_ms


def synthetic_frame(width: int = 640, height: int = 360) -> np.ndarray:
    """Gambar uji yang selalu sama, seukuran siaran kecil kamera."""
    frame = np.empty((height, width, 3), dtype=np.uint8)
    frame[:, :, 0] = np.linspace(0, 255, width).astype(np.uint8)[None, :]
    frame[:, :, 1] = np.linspace(0, 255, height).astype(np.uint8)[:, None]
    frame[:, :, 2] = 128
    return frame


def measure(
    detector: Any, runs: int = 30, warmup: int = 3, clock: Callable[[], float] = time.perf_counter
) -> Measurement:
    """Jalankan deteksi berulang pada gambar uji. Beberapa putaran pertama dibuang karena selalu lebih lambat."""
    frame = synthetic_frame()
    for _ in range(warmup):
        detector.detect(frame)
    samples = []
    for _ in range(runs):
        started = clock()
        detector.detect(frame)
        samples.append((clock() - started) * 1000.0)
    samples.sort()
    slow = samples[min(len(samples) - 1, int(len(samples) * 0.9))]
    return Measurement(runs=runs, median_ms=statistics.median(samples), slow_ms=slow)


def load(measurement: Measurement, cameras: int, fps: float) -> float:
    """Bagian waktu yang habis untuk deteksi: 1.0 berarti komputer bekerja tanpa jeda sama sekali."""
    return cameras * fps * measurement.median_ms / 1000.0


def verdict(measurement: Measurement, cameras: int, fps: float) -> str:
    used = load(measurement, cameras, fps)
    if used <= COMFORT_LOAD:
        return ENOUGH
    return TIGHT if used <= 1.0 else SHORT
