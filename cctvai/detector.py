"""Menjalankan model deteksi (ONNX) di prosesor: satu gambar masuk, daftar deteksi keluar."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import numpy as np

from . import vision
from .config import DetectConfig
from .errors import KitError, library_problem
from .models import COCO_NAMES, Groups, builtin_groups, custom_groups, model_path
from .vision import Detection

DEFAULT_SIDE = 640
INSTALL_HINT = "python -m cctvai pasang"


def _input_size(shape: Sequence[Any]) -> tuple[int, int]:
    """Tinggi dan lebar masukan model. Ukuran yang tidak ditetapkan model dianggap 640."""
    sides = list(shape)
    if len(sides) != 4:
        raise KitError(f"Model deteksi tidak bisa dipakai: masukannya bukan gambar (bentuk {sides}).")
    height, width = (side if isinstance(side, int) and side > 0 else DEFAULT_SIDE for side in sides[2:])
    return height, width


class Detector:
    """Satu model yang sudah dimuat. Dipanggil bergantian dari satu utas.

    groups harus cocok dengan jumlah kelas model (class_total); load_detector yang memeriksanya.
    """

    def __init__(self, session: Any, groups: Groups, threshold: float) -> None:
        model_input = session.get_inputs()[0]
        self._session = session
        self._input_name = model_input.name
        self._groups = groups
        self._threshold = threshold
        self.input_size = _input_size(model_input.shape)
        height, width = self.input_size
        # Uji jalan dengan gambar kosong: tata letak keluaran dan jumlah kelas dikenali dari bentuk hasilnya.
        trial = self._run(np.zeros((1, 3, height, width), dtype=np.float32))
        try:
            self.layout = vision.layout_of(trial.shape)
            self.class_total = vision.class_count(trial.shape)
            vision.decode(trial, self.input_size)
        except ValueError as exc:
            raise KitError(f"Model deteksi tidak bisa dipakai: {exc}.") from exc
        # Bentuk keluarannya sama dengan model tanpa decode, jadi hanya angkanya yang bisa membedakan.
        self.decoded_inside = self.layout == vision.YOLOX and vision.decoded_inside(trial)

    def _run(self, tensor: np.ndarray) -> np.ndarray:
        try:
            outputs = self._session.run(None, {self._input_name: tensor})
        except Exception as exc:  # Pustaka model punya banyak jenis galat sendiri; semuanya berarti model gagal jalan.
            reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
            raise KitError(f"Model deteksi gagal dijalankan: {reason}") from exc
        return np.asarray(outputs[0])

    def detect(self, frame: np.ndarray) -> list[Detection]:
        """frame: gambar merah-hijau-biru berbentuk (tinggi, lebar, 3), tiap nilai 0 sampai 255."""
        canvas, fit = vision.fit_frame(frame, self.input_size, centered=self.layout == vision.YOLOV8)
        output = self._run(vision.to_input(canvas, self.layout))
        try:
            boxes, scores = vision.decode(output, self.input_size)
        except ValueError as exc:
            raise KitError(f"Model deteksi tidak bisa dipakai: {exc}.") from exc
        height, width = frame.shape[:2]
        return vision.pick(boxes, scores, self._groups, self._threshold, fit, (width, height))


def load_detector(detect: DetectConfig, data_dir: Path, threads: int | None = None) -> Detector:
    """Muat model yang dipilih di pengaturan. threads: jumlah inti prosesor yang dipakai (None: diatur otomatis)."""
    custom = detect.custom_model is not None
    if custom:
        path = detect.custom_model
        groups, expected = custom_groups(detect.custom_classes), len(detect.custom_classes)
        missing = f"Berkas model khusus tidak ditemukan: {path}. Periksa model_khusus di bagian [deteksi] pengaturan.ini."
        broken = f"Berkas model khusus tidak bisa dibuka sebagai model ONNX: {path}"
    else:
        path = model_path(data_dir, detect.model)
        groups, expected = builtin_groups(), len(COCO_NAMES)
        missing = f"Model deteksi '{detect.model}' belum ada di {path.parent}. Jalankan dulu: {INSTALL_HINT}"
        broken = f"Berkas model deteksi rusak: {path}. Jalankan lagi: {INSTALL_HINT}"
    if not path.is_file():
        raise KitError(missing)
    # Dimuat di sini, bukan di awal berkas, supaya perintah lain tidak ikut menunggu pustaka yang berat ini.
    # Gagal dimuat menjadi KitError, supaya pemanggil (dashboard, jalan) bisa mematikan deteksi saja.
    try:
        import onnxruntime
    except ImportError as exc:
        raise KitError(library_problem(exc) or str(exc)) from exc

    options = onnxruntime.SessionOptions()
    options.log_severity_level = 3
    options.inter_op_num_threads = 1
    # Inti CPU tidur di antara dua gambar, bukan berputar menunggu: 2 gambar per detik jadi tidak menyita laptop.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    if threads:
        options.intra_op_num_threads = threads
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise KitError(f"Berkas model tidak bisa dibaca: {path} ({exc.strerror or exc}).") from exc
    try:
        session = onnxruntime.InferenceSession(content, sess_options=options, providers=["CPUExecutionProvider"])
    except Exception as exc:  # Berkas yang bukan model ONNX ditolak pustakanya dengan berbagai jenis galat.
        raise KitError(broken) from exc
    detector = Detector(session, groups, detect.threshold)
    if detector.decoded_inside:
        if not custom:
            raise KitError(broken)
        raise KitError(
            "Model khusus ini diekspor dengan --decode_in_inference, jadi kotak deteksinya akan salah tempat. "
            "Ekspor ulang model YOLOX tanpa opsi itu, lalu jalankan lagi."
        )
    if detector.class_total != expected:
        if not custom:
            raise KitError(broken)
        raise KitError(
            f"Model khusus mengenali {detector.class_total} kelas, tetapi kelas_khusus di pengaturan.ini berisi "
            f"{expected} nama. Tulis nama semua kelas model itu, berurutan seperti saat model dilatih."
        )
    return detector
