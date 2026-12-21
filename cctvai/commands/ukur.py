"""Perintah ukur: seberapa cepat komputer ini menjalankan deteksi."""
from __future__ import annotations

import argparse
from pathlib import Path

from ..bench import SHORT, TIGHT, Measurement, load, measure, verdict
from ..config import DetectConfig, load_config
from ..detector import load_detector
from . import add_config_argument, add_data_dir_argument, resolve_data_dir

NAME = "ukur"
HELP = "Ukur kecepatan deteksi di komputer ini"
RUNS = 30
ADVICE = {
    TIGHT: "Saran: komputer ini bekerja hampir tanpa jeda. Turunkan fps di bagian [deteksi] atau kurangi kamera.",
    SHORT: "Saran: pakai model ringan, turunkan fps di bagian [deteksi], atau kurangi jumlah kamera.",
}


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("isi dengan angka 1 atau lebih")
    return value


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    add_data_dir_argument(parser)
    parser.add_argument(
        "--inti",
        type=positive,
        default=None,
        metavar="JUMLAH",
        help="Batasi jumlah inti prosesor yang dipakai, untuk memperkirakan komputer yang lebih lemah",
    )


def model_label(detect: DetectConfig) -> str:
    if detect.custom_model is not None:
        return f"model khusus {detect.custom_model.name}"
    return f"model {detect.model}"


def report(result: Measurement, cameras: int, fps: float) -> list[str]:
    outcome = verdict(result, cameras, fps)
    lines = [
        f"  Waktu per gambar : {result.median_ms:.1f} ms (9 dari 10 gambar selesai dalam {result.slow_ms:.1f} ms)",
        f"  Kecepatan        : {result.fps:.0f} gambar per detik",
        f"  Kebutuhan        : {cameras} kamera x {fps:g} gambar per detik = {cameras * fps:g} gambar per detik",
        f"  Hasil            : {outcome} (terpakai {load(result, cameras, fps) * 100:.0f}% dari kemampuan)",
    ]
    if outcome in ADVICE:
        lines.append(f"  {ADVICE[outcome]}")
    return lines


def run(args: argparse.Namespace) -> int:
    if Path(args.pengaturan).is_file():
        config = load_config(args.pengaturan)
        detect, cameras = config.detect, max(1, len(config.cameras))
        data_dir = Path(args.folder_data).resolve() if args.folder_data else config.data_dir
    else:
        detect, cameras, data_dir = DetectConfig(), 1, resolve_data_dir(args)
        print(f"Berkas {args.pengaturan} belum ada: memakai model ringan dan hitungan 1 kamera.")
    detector = load_detector(detect, data_dir, threads=args.inti)
    limit = f", dibatasi {args.inti} inti prosesor" if args.inti else ""
    print(f"Mengukur kecepatan deteksi ({model_label(detect)}, {RUNS} gambar 640x360{limit}) ...")
    for line in report(measure(detector, runs=RUNS), cameras, detect.fps):
        print(line)
    if args.inti:
        print("  Catatan: angka dengan --inti adalah perkiraan untuk komputer yang lebih lemah, bukan hasil uji di sana.")
    return 0
