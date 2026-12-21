from __future__ import annotations

import numpy as np
import pytest

from cctvai import bench


class CountingDetector:
    def __init__(self):
        self.frames = []

    def detect(self, frame):
        self.frames.append(frame)
        return []


def stepping_clock(durations_ms):
    """Jam tiruan: tiap pasang pembacaan berjarak sesuai daftar (milidetik)."""
    times = [0.0]
    for duration in durations_ms:
        times.append(times[-1] + duration / 1000.0)
        times.append(times[-1])
    readings = iter(times[1:])
    state = {"now": 0.0}

    def clock():
        current = state["now"]
        state["now"] = next(readings, current)
        return current

    return clock


def test_gambar_uji_selalu_sama_dan_seukuran_siaran_kecil():
    frame = bench.synthetic_frame()
    assert frame.shape == (360, 640, 3) and frame.dtype == np.uint8
    assert np.array_equal(frame, bench.synthetic_frame())
    assert frame.min() == 0 and frame.max() == 255


def test_pengukuran_memakai_nilai_tengah_dan_membuang_pemanasan():
    detector = CountingDetector()
    result = bench.measure(detector, runs=5, warmup=2, clock=stepping_clock([10, 10, 10, 10, 50]))
    assert len(detector.frames) == 7
    assert result.runs == 5
    assert result.median_ms == pytest.approx(10.0)
    assert result.slow_ms == pytest.approx(50.0)
    assert result.fps == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("median_ms", "cameras", "fps", "expected"),
    [
        (20.0, 1, 2.0, bench.ENOUGH),
        (250.0, 1, 2.0, bench.ENOUGH),
        (100.0, 4, 2.0, bench.TIGHT),
        (500.0, 1, 2.0, bench.TIGHT),
        (300.0, 2, 2.0, bench.SHORT),
    ],
)
def test_vonis_dari_beban_kerja(median_ms, cameras, fps, expected):
    result = bench.Measurement(runs=30, median_ms=median_ms, slow_ms=median_ms)
    assert bench.verdict(result, cameras, fps) == expected


def test_beban_adalah_bagian_waktu_yang_terpakai():
    result = bench.Measurement(runs=30, median_ms=100.0, slow_ms=120.0)
    assert bench.load(result, cameras=4, fps=2.0) == pytest.approx(0.8)
