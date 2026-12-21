"""Mengolah gambar masuk dan keluaran model deteksi dengan numpy dan Pillow saja (tanpa OpenCV)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np
from PIL import Image

from .models import Groups

YOLOX = "yolox"
YOLOV8 = "yolov8"
PAD_VALUE = 114
STRIDES = (8, 16, 32)
NMS_LIMIT = 0.45


@dataclass(frozen=True)
class Detection:
    label: str
    score: float
    # Kiri, atas, kanan, bawah dalam piksel gambar asal.
    box: tuple[float, float, float, float]

    @property
    def center(self) -> tuple[float, float]:
        left, top, right, bottom = self.box
        return ((left + right) / 2, (top + bottom) / 2)


@dataclass(frozen=True)
class Fit:
    """Cara gambar asal ditempatkan di kanvas masukan model: dikecilkan sebesar scale, digeser left dan top piksel."""

    scale: float
    left: int
    top: int


def fit_frame(frame: np.ndarray, size: tuple[int, int], centered: bool) -> tuple[np.ndarray, Fit]:
    """Kecilkan gambar (tinggi x lebar x 3, RGB) agar muat di kanvas size = (tinggi, lebar); sisanya diisi abu-abu."""
    source_height, source_width = frame.shape[:2]
    height, width = size
    scale = min(height / source_height, width / source_width)
    new_width, new_height = max(1, int(source_width * scale)), max(1, int(source_height * scale))
    resized = np.asarray(Image.fromarray(frame).resize((new_width, new_height), Image.Resampling.BILINEAR))
    canvas = np.full((height, width, 3), PAD_VALUE, dtype=np.uint8)
    left = (width - new_width) // 2 if centered else 0
    top = (height - new_height) // 2 if centered else 0
    canvas[top : top + new_height, left : left + new_width] = resized
    return canvas, Fit(scale=scale, left=left, top=top)


def to_input(canvas: np.ndarray, layout: str) -> np.ndarray:
    """Kanvas menjadi masukan model. YOLOX: urutan biru-hijau-merah, nilai 0-255. YOLOv8: merah-hijau-biru, nilai 0-1."""
    if layout == YOLOX:
        pixels = canvas[:, :, ::-1].astype(np.float32)
    else:
        pixels = canvas.astype(np.float32) / 255.0
    return np.ascontiguousarray(pixels.transpose(2, 0, 1)[None])


def layout_of(shape: Sequence[int]) -> str:
    """Kenali tata letak keluaran: YOLOX [1, kotak, 5 + kelas], YOLOv8 [1, 4 + kelas, kotak]."""
    if len(shape) != 3 or shape[0] != 1:
        raise ValueError(f"bentuk keluaran model tidak dikenal: {tuple(shape)}")
    return YOLOX if shape[1] > shape[2] else YOLOV8


def class_count(shape: Sequence[int]) -> int:
    count = shape[2] - 5 if layout_of(shape) == YOLOX else shape[1] - 4
    if count < 1:
        raise ValueError(f"bentuk keluaran model tidak dikenal: {tuple(shape)}")
    return count


def decoded_inside(output: np.ndarray) -> bool:
    """Apakah keluaran YOLOX sudah didecode di dalam model (diekspor dengan --decode_in_inference).

    Model seperti itu mengeluarkan pusat kotak dalam piksel, sampai selebar gambar. Model tanpa decode mengeluarkan
    geseran kecil dari kotak kisinya (di bawah 5 pada kedua model resmi). Geseran lebih dari langkah kisi terbesar
    tidak masuk akal bagi model tanpa decode.
    """
    return float(np.abs(output[0][:, :2]).max()) > max(STRIDES)


def _decode_yolox(rows: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    height, width = size
    grids, strides = [], []
    for stride in STRIDES:
        grid_height, grid_width = height // stride, width // stride
        columns, lines = np.meshgrid(np.arange(grid_width), np.arange(grid_height))
        grids.append(np.stack((columns, lines), axis=2).reshape(-1, 2))
        strides.append(np.full((grid_height * grid_width, 1), stride))
    grid, stride = np.concatenate(grids), np.concatenate(strides)
    if len(grid) != len(rows):
        raise ValueError(
            f"jumlah kotak keluaran model ({len(rows)}) tidak cocok dengan ukuran masukan {width}x{height}"
        )
    centers = (rows[:, :2] + grid) * stride
    # Dijepit supaya keluaran yang ngawur tidak membuat angka meluap.
    sizes = np.exp(np.clip(rows[:, 2:4], -20.0, 20.0)) * stride
    return np.concatenate((centers - sizes / 2, centers + sizes / 2), axis=1), rows[:, 4:5] * rows[:, 5:]


def _decode_yolov8(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    centers, sizes = rows[:, :2], rows[:, 2:4]
    return np.concatenate((centers - sizes / 2, centers + sizes / 2), axis=1), rows[:, 4:]


def decode(output: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    """Keluaran mentah model menjadi (kotak [N, 4] dalam piksel kanvas, skor [N, jumlah kelas])."""
    if layout_of(output.shape) == YOLOX:
        return _decode_yolox(output[0], size)
    return _decode_yolov8(output[0].T)


def nms(boxes: np.ndarray, scores: np.ndarray, limit: float = NMS_LIMIT) -> list[int]:
    """Dari kotak yang saling bertumpuk, simpan yang skornya tertinggi. Hasil: nomor kotak, skor tertinggi dulu."""
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        first, rest = order[0], order[1:]
        keep.append(int(first))
        left = np.maximum(boxes[first, 0], boxes[rest, 0])
        top = np.maximum(boxes[first, 1], boxes[rest, 1])
        right = np.minimum(boxes[first, 2], boxes[rest, 2])
        bottom = np.minimum(boxes[first, 3], boxes[rest, 3])
        shared = np.clip(right - left, 0, None) * np.clip(bottom - top, 0, None)
        overlap = shared / (areas[first] + areas[rest] - shared + 1e-9)
        order = rest[overlap <= limit]
    return keep


def pick(
    boxes: np.ndarray,
    scores: np.ndarray,
    groups: Groups,
    threshold: float,
    fit: Fit,
    frame_size: tuple[int, int],
) -> list[Detection]:
    """Pilih deteksi per nama kelas kit, lalu kembalikan kotaknya ke ukuran gambar asal (lebar, tinggi)."""
    width, height = frame_size
    found: list[Detection] = []
    for label, members in groups:
        best = scores[:, list(members)].max(axis=1)
        chosen = np.flatnonzero(best >= threshold)
        if not chosen.size:
            continue
        candidates, values = boxes[chosen], best[chosen]
        for index in nms(candidates, values):
            left = min(max((float(candidates[index, 0]) - fit.left) / fit.scale, 0.0), float(width))
            top = min(max((float(candidates[index, 1]) - fit.top) / fit.scale, 0.0), float(height))
            right = min(max((float(candidates[index, 2]) - fit.left) / fit.scale, 0.0), float(width))
            bottom = min(max((float(candidates[index, 3]) - fit.top) / fit.scale, 0.0), float(height))
            if right - left < 1.0 or bottom - top < 1.0:
                continue
            found.append(Detection(label=label, score=float(values[index]), box=(left, top, right, bottom)))
    found.sort(key=lambda item: -item.score)
    return found


def inside_zone(
    detection: Detection, zone: tuple[float, float, float, float], frame_size: tuple[int, int]
) -> bool:
    """Zona ditulis dalam persen (kiri, atas, kanan, bawah). Yang dinilai adalah titik tengah kotak."""
    width, height = frame_size
    x, y = detection.center
    left, top, right, bottom = zone
    return left <= x * 100.0 / width <= right and top <= y * 100.0 / height <= bottom
