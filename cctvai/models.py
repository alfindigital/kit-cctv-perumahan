"""Model deteksi bawaan: nama berkas, sumber resmi, sidik jari, dan kelas yang dipakai kit."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

RELEASE = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0"
ANIMAL_LABEL = "hewan"


@dataclass(frozen=True)
class ModelInfo:
    key: str
    file_name: str
    url: str
    sha256: str
    size_mb: int


MODELS: dict[str, ModelInfo] = {
    "ringan": ModelInfo(
        key="ringan",
        file_name="yolox_tiny.onnx",
        url=f"{RELEASE}/yolox_tiny.onnx",
        sha256="427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7",
        size_mb=20,
    ),
    "akurat": ModelInfo(
        key="akurat",
        file_name="yolox_s.onnx",
        url=f"{RELEASE}/yolox_s.onnx",
        sha256="c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063",
        size_mb=36,
    ),
}

# Urutan 80 kelas yang dikenali model bawaan (urutan dataset COCO).
COCO_NAMES: tuple[str, ...] = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)  # fmt: skip

# Nama kelas di kit dan kelas model bawaan yang masuk ke dalamnya. Kelas lain diabaikan.
BUILTIN_MEMBERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("orang", ("person",)),
    ("mobil", ("car", "bus", "truck")),
    ("motor", ("motorcycle",)),
    (ANIMAL_LABEL, ("bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe")),
)

Groups = tuple[tuple[str, tuple[int, ...]], ...]


def models_dir(data_dir: Path) -> Path:
    return data_dir / "model"


def model_path(data_dir: Path, key: str) -> Path:
    return models_dir(data_dir) / MODELS[key].file_name


def builtin_groups() -> Groups:
    """Pasangan (nama kelas kit, nomor kelas model) untuk model bawaan."""
    return tuple((label, tuple(COCO_NAMES.index(name) for name in names)) for label, names in BUILTIN_MEMBERS)


def custom_groups(names: tuple[str, ...]) -> Groups:
    """Model khusus: nama ke-n di kelas_khusus adalah kelas nomor n di model itu."""
    return tuple((name, (index,)) for index, name in enumerate(names))
