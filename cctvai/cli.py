"""Pintu masuk baris perintah: python -m cctvai <perintah>."""
from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
from types import ModuleType

from . import __version__, commands
from .errors import KitError, library_problem
from .redact import flush_logging, redact, setup_logging
def load_commands() -> list[ModuleType]:
    names = sorted(info.name for info in pkgutil.iter_modules(commands.__path__))
    return [importlib.import_module(f"{commands.__name__}.{name}") for name in names]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m cctvai", description="CCTV AI Kit")
    parser.add_argument("--versi", action="version", version=f"cctvai {__version__}")
    parser.add_argument("--rinci", action="store_true", help="Tampilkan catatan rinci untuk mencari masalah")
    children = parser.add_subparsers(dest="perintah", metavar="perintah")
    for module in load_commands():
        child = children.add_parser(module.NAME, help=module.HELP, description=module.HELP)
        module.add_arguments(child)
        child.set_defaults(_run=module.run)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser()
    except ImportError as exc:
        hint = library_problem(exc)
        if hint is None:
            # Galat impor di kode kit sendiri adalah cacat program, bukan pustaka yang belum dipasang.
            raise
        print(f"Galat: {hint}", file=sys.stderr)
        return 2
    args = parser.parse_args(argv)
    setup_logging(args.rinci)
    run = getattr(args, "_run", None)
    if run is None:
        parser.print_help()
        return 1
    try:
        try:
            return int(run(args) or 0)
        finally:
            # Catatan ditulis utas layar; tunggu dulu supaya pesan galat di bawah tetap muncul paling akhir.
            flush_logging()
    except ImportError as exc:
        # Pustaka berat (model deteksi, dashboard) baru dimuat saat perintahnya dijalankan.
        hint = library_problem(exc)
        if hint is None:
            raise
        print(f"Galat: {hint}", file=sys.stderr)
        return 2
    except KitError as exc:
        print(f"Galat: {redact(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Dihentikan.", file=sys.stderr)
        return 130
