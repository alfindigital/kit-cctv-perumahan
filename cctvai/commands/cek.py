"""Perintah cek: cari kamera di jaringan, uji siarannya, lalu cetak laporan dan potongan pengaturan."""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
from pathlib import Path

from ..checker import BRAND_PATHS, ascii_safe, check_camera, config_snippet, format_report, save_camera
from ..config import CAMERA_KEY_RE
from ..discover import discover
from ..errors import KitError
from . import add_config_argument

NAME = "cek"
HELP = "Cari kamera, uji siarannya, cetak laporan dan potongan pengaturan"
DEFAULT_USER = "admin"
DEFAULT_KEY = "depan"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_config_argument(parser)
    parser.add_argument(
        "--ip", metavar="ALAMAT", help="Alamat IP kamera, contoh 192.168.1.50. Tanpa ini: cari kamera di jaringan"
    )
    parser.add_argument(
        "--pengguna", default=DEFAULT_USER, metavar="NAMA", help=f"Nama pengguna kamera (bawaan: {DEFAULT_USER})"
    )
    secret = parser.add_mutually_exclusive_group()
    secret.add_argument(
        "--sandi-env",
        metavar="VARIABEL",
        help="Ambil kata sandi dari variabel lingkungan ini. Tanpa ini kata sandi ditanyakan, ketikannya tidak terlihat",
    )
    secret.add_argument("--tanpa-sandi", action="store_true", help="Kamera tidak memakai kata sandi")
    parser.add_argument("--merek", choices=sorted(BRAND_PATHS), help="Hanya coba pola alamat satu merek")
    parser.add_argument(
        "--nama",
        default=DEFAULT_KEY,
        metavar="NAMA",
        help=f"Nama pendek kamera untuk judul [kamera.NAMA]: huruf kecil dan angka (bawaan: {DEFAULT_KEY})",
    )
    parser.add_argument(
        "--simpan",
        action="store_true",
        help="Tulis kamera yang ditemukan ke berkas pengaturan, lengkap dengan kata sandinya",
    )


def valid_ip(text: str) -> str:
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        address = None
    if address is None or address.version != 4:
        raise KitError(
            "--ip harus alamat IP kamera berbentuk empat angka, contoh 192.168.1.50. "
            "Alamat itu terlihat di aplikasi kamera atau di halaman router."
        )
    return str(address)


def ask_login(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Nama pengguna dan kata sandi kamera. Kata sandi tidak pernah diterima lewat baris perintah."""
    if args.tanpa_sandi:
        return None, None
    if args.sandi_env:
        password = os.environ.get(args.sandi_env, "")
        if not password:
            raise KitError(f"Variabel lingkungan {args.sandi_env} belum diisi di jendela ini.")
        return args.pengguna, password
    print(f"Nama pengguna kamera: {args.pengguna} (bila berbeda, ulangi dengan --pengguna NAMA)")
    password = getpass.getpass("Kata sandi kamera (ketikan tidak terlihat; Enter saja bila tanpa kata sandi): ")
    if not password:
        return None, None
    return args.pengguna, password


def list_cameras(timeout: float = 3.0) -> int:
    print(f"Mencari kamera ONVIF di jaringan ini ({timeout:g} detik) ...")
    devices = discover(timeout)
    if not devices:
        print("Tidak ada kamera yang menjawab. Itu biasa terjadi bila ONVIF belum dinyalakan di aplikasi kamera,")
        print("atau komputer dan kamera berada di jaringan yang berbeda.")
        print("Bila alamat IP kamera sudah diketahui (lihat di aplikasi kamera atau halaman router), jalankan:")
        print("  python -m cctvai cek --ip ALAMAT-KAMERA")
        return 1
    print(f"Ditemukan {len(devices)} kamera:")
    for device in devices:
        label = " ".join(part for part in (device.hardware, device.name) if part) or "tanpa nama"
        print(f"  {device.ip:<15}  {ascii_safe(label)}")
    print("Periksa salah satunya dengan:")
    print(f"  python -m cctvai cek --ip {devices[0].ip}")
    return 0


def run(args: argparse.Namespace) -> int:
    if not args.ip:
        if args.simpan:
            raise KitError("--simpan dipakai bersama --ip, contoh: python -m cctvai cek --ip 192.168.1.50 --simpan")
        return list_cameras()
    ip = valid_ip(args.ip)
    if not CAMERA_KEY_RE.match(args.nama):
        raise KitError(
            "--nama hanya boleh huruf kecil dan angka, diawali huruf, paling banyak 20 karakter. Contoh: --nama depan"
        )
    user, password = ask_login(args)
    print(f"Memeriksa kamera {ip}. Ini bisa makan waktu sampai satu menit.")
    result = check_camera(ip, user, password, brand=args.merek, say=lambda text: print(f"  {text}"))
    print("")
    print(format_report(result))
    if result.main is None:
        return 1
    key, name = args.nama, f"Kamera {args.nama.capitalize()}"
    print("")
    if args.simpan:
        path = save_camera(Path(args.pengaturan), result, key, name, password)
        print(f"Kamera '{key}' sudah ditulis ke {path}.")
        if password:
            print("Kata sandi kamera sekarang tertulis di berkas itu. Jangan bagikan berkas itu atau fotonya.")
        print("Berikutnya: isi bagian [telegram] di berkas itu, lalu jalankan: python -m cctvai rekam")
        return 0
    hint = " (ganti KATASANDI dengan kata sandi kamera)" if result.has_password else ""
    print(f"Potongan untuk pengaturan.ini{hint}:")
    print("")
    print(config_snippet(result, key, name))
    print("")
    print("Supaya program yang menuliskannya, lengkap dengan kata sandi, ulangi perintah tadi dengan tambahan --simpan")
    return 0
