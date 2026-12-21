"""Perintah tiruan: kamera tiruan untuk latihan tanpa kamera sungguhan."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from ..hub import wait_stream
from ..probe import describe
from ..procs import shut_down
from ..simulator import SAMPLE_VIDEO, SIM_RTSP_PORT, start_simulator, stream_urls
from . import add_config_argument, add_data_dir_argument, resolve_data_dir

NAME = "tiruan"
HELP = "Jalankan kamera tiruan untuk latihan tanpa kamera"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    add_data_dir_argument(parser)
    parser.add_argument("--port", type=int, default=SIM_RTSP_PORT, help=f"Port kamera tiruan (bawaan {SIM_RTSP_PORT})")
    parser.add_argument("--codec", choices=("h264", "h265"), default="h264", help="Jenis gambar (bawaan h264)")
    parser.add_argument("--suara", action="store_true", help="Sertakan suara nada uji")
    parser.add_argument(
        "--video",
        nargs="?",
        const=str(SAMPLE_VIDEO),
        default=None,
        metavar="BERKAS",
        help="Siarkan berkas video berulang-ulang, bukan pola uji. Tanpa BERKAS: video contoh bawaan kit",
    )
    parser.add_argument(
        "--durasi", type=float, default=None, metavar="DETIK", help="Berhenti sendiri setelah sekian detik"
    )


def run(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(args)
    video = Path(args.video).resolve() if args.video else None
    server, publisher = start_simulator(data_dir, port=args.port, codec=args.codec, audio=args.suara, video=video)
    try:
        main_url, small_url = stream_urls(args.port)
        info = wait_stream(main_url, 30.0)
        print(f"Kamera tiruan menyala: {describe(info)}")
        print(f"Isi siaran: {video.name + ' (diputar berulang)' if video else 'pola uji'}")
        print("Tempel bagian ini ke pengaturan.ini:")
        print("")
        print("[kamera.tiruan]")
        print("nama = Kamera Tiruan")
        print(f"rtsp_utama = {main_url}")
        print(f"rtsp_kecil = {small_url}")
        print("")
        print("Biarkan jendela ini terbuka selama latihan. Tekan Ctrl+C untuk berhenti.")
        deadline = None if args.durasi is None else time.monotonic() + args.durasi
        try:
            while deadline is None or time.monotonic() < deadline:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        print("Kamera tiruan dihentikan.")
    finally:
        shut_down(publisher.stop, server.stop)
    return 0
