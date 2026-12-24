"""Aturan keras proyek yang diikat ke tes. Tes ini gagal begitu salah satu aturan dilanggar."""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
REPO = KIT
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".wrangler", "node_modules", "data", "sementara-tes"}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".ini", ".json", ".js", ".html", ".css", ".yml", ".yaml", ".toml", ".xml", ".svg"}
TEXT_NAMES = {".gitignore", "_headers", "_redirects"}
# Folder lama yang sudah ada sebelum aturan nama berlaku. Jangan diganti namanya; menambah isi daftar ini perlu izin owner.
LEGACY_DIRS: set[str] = set()
# Berkas yang cocok pola rahasia tetapi sudah diperiksa manusia dan terbukti bukan rahasia. Isi dengan jalur relatif.
REVIEWED_FILES: set[str] = set()

ALLOWED_IMPORTS = {"cctvai", "telegram", "httpx", "numpy", "onnxruntime", "PIL", "fastapi", "uvicorn", "pytest"}
TEST_HELPERS = {"helpers", "fake_telegram", "fake_onvif", "fake_ai"}
ALLOWED_REQUIREMENTS = {"python-telegram-bot", "httpx", "numpy", "onnxruntime", "pillow", "fastapi", "uvicorn", "pytest"}
# Kata sandi palsu yang boleh tertulis di dalam alamat contoh. Kata sandi sungguhan tidak pernah boleh masuk berkas.
FAKE_PASSWORDS = {"KATASANDI", "PASSWORD", "rahasia", "salah", "pass", "p%40ss%23w%261", "***"}

SECRET_PATTERNS = {
    "token bot Telegram": re.compile(r"(?<![0-9A-Za-z])\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"),
    "kunci API berawalan sk": re.compile(r"\bsk[-_][A-Za-z0-9_-]{24,}"),
    "token Bearer": re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}"),
}
URL_PASSWORD = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@\"'<>]*:([^/\s@\"'<>]+)@")


def skipped(path: Path, base: Path) -> bool:
    return bool(set(path.relative_to(base).parts) & SKIP_DIRS)


def read_text(path: Path) -> str | None:
    if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in TEXT_NAMES:
        return None
    if path.stat().st_size > 2_000_000:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def test_tidak_ada_rahasia_tertulis_di_berkas():
    found = []
    for path in sorted(REPO.rglob("*")):
        if not path.is_file() or skipped(path, REPO):
            continue
        where = path.relative_to(REPO).as_posix()
        text = read_text(path)
        if text is None or where in REVIEWED_FILES:
            continue
        for label, pattern in SECRET_PATTERNS.items():
            for match in pattern.finditer(text):
                found.append(f"{where} baris {text.count(chr(10), 0, match.start()) + 1}: {label}")
        for match in URL_PASSWORD.finditer(text):
            password = match.group(1)
            if len(password) < 4 or password in FAKE_PASSWORDS or any(mark in password for mark in "{}$"):
                continue
            found.append(f"{where} baris {text.count(chr(10), 0, match.start()) + 1}: kata sandi di dalam alamat")
    assert not found, "Rahasia atau kata sandi tertulis di berkas:\n" + "\n".join(found)


def test_hanya_impor_yang_diizinkan():
    allowed = set(sys.stdlib_module_names) | ALLOWED_IMPORTS | TEST_HELPERS
    bad = []
    for path in sorted(KIT.rglob("*.py")):
        if skipped(path, KIT):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            bad += [f"{path.relative_to(KIT).as_posix()}: {root}" for root in roots if root not in allowed]
    assert not bad, "Impor di luar daftar izin (Ultralytics, OpenCV, dan PyTorch dilarang):\n" + "\n".join(bad)


def test_dependensi_terkunci_dan_dari_daftar_izin():
    bad = []
    for name in ("requirements.txt", "requirements-dev.txt"):
        for line in (KIT / name).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-r "):
                continue
            match = re.match(r"^([A-Za-z0-9_.-]+)(\[[A-Za-z0-9_,-]+\])?==[0-9][0-9A-Za-z.]*$", line)
            if not match or match.group(1).lower() not in ALLOWED_REQUIREMENTS:
                bad.append(f"{name}: {line}")
    assert not bad, "Dependensi harus dari daftar izin dan dikunci dengan ==:\n" + "\n".join(bad)


def test_nama_folder_huruf_kecil_tanpa_spasi():
    bad = []
    for path in sorted(REPO.rglob("*")):
        if not path.is_dir() or skipped(path, REPO):
            continue
        where = path.relative_to(REPO).as_posix()
        if where == ".github" or where in LEGACY_DIRS:  # Nama baku GitHub Actions, isi folder tetap diperiksa.
            continue
        if not re.match(r"^[a-z0-9][a-z0-9-]*$", path.name):
            bad.append(where)
    assert not bad, "Nama folder harus huruf kecil, angka, dan tanda hubung:\n" + "\n".join(bad)


def test_tidak_ada_tanda_pisah_panjang_di_tulisan_kita():
    dashes = (chr(0x2014), chr(0x2013))
    bad = []
    for base in (KIT,):
        for path in sorted(base.rglob("*")):
            if not path.is_file() or skipped(path, REPO):
                continue
            text = read_text(path)
            if text is not None and any(dash in text for dash in dashes):
                bad.append(path.relative_to(REPO).as_posix())
    assert not bad, "Tanda pisah panjang ditemukan di:\n" + "\n".join(bad)
