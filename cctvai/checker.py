"""Memeriksa satu kamera: mencari ONVIF, mencoba alamat siaran yang umum, lalu menyusun laporan dan potongan pengaturan."""
from __future__ import annotations

import logging
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.parse import quote, urlsplit

from .config import CAMERA_KEY_RE, ENV_RE, parse_rtsp_url, with_credentials
from .errors import KitError
from .onvif import COMMON_PORTS, DEVICE_PATH, OnvifError, OnvifReport, find_onvif
from .probe import ProbeError, StreamInfo, describe, probe
from .redact import register_secret
from .simulator import MAIN_PATH, SIM_RTSP_PORT, SMALL_PATH

PLACEHOLDER = "KATASANDI"
ONVIF_SOURCE = "ONVIF"
PROBE_SECONDS = 8.0
PORT_SECONDS = 1.5
MAX_ONVIF_PROFILES = 4
BIG_CLOCK_OFFSET = 120.0
EXAMPLE_FILE = Path(__file__).resolve().parents[1] / "contoh" / "pengaturan.contoh.ini"
SAVE_NOTE = "# Ditambahkan oleh perintah: python -m cctvai cek --simpan"
OUTCOME_TEXT = {
    "ok": "tersambung",
    "auth": "nama pengguna atau kata sandi ditolak",
    "not_found": "alamat itu tidak ada di kamera ini",
    "unreachable": "tidak menjawab",
    "timeout": "terlalu lama menjawab",
    "invalid": "siaran tidak terbaca",
    "port_closed": "port tertutup",
}
LOG = logging.getLogger("cctvai.checker")


@dataclass(frozen=True)
class Candidate:
    """Satu pola alamat siaran: port, jalur siaran utama, dan jalur siaran kecil."""

    label: str
    port: int
    main_path: str
    small_path: str | None = None


# Pola alamat tiap merek. Bardi dan V380 dari sumber publik; Tapo dari dokumentasi resmi TP-Link.
# Urutan di sini adalah urutan mencoba.
BRAND_PATHS: dict[str, Candidate] = {
    "bardi": Candidate("Bardi", 8554, "/Streaming/Channels/101", "/Streaming/Channels/102"),
    "v380": Candidate("V380", 554, "/live/ch00_0", "/live/ch00_1"),
    "tapo": Candidate("Tapo", 554, "/stream1", "/stream2"),
    "tiruan": Candidate("kamera tiruan", SIM_RTSP_PORT, f"/{MAIN_PATH}", f"/{SMALL_PATH}"),
}


@dataclass(frozen=True)
class FoundStream:
    """Siaran yang terbukti bisa dibaca. Alamatnya disimpan TANPA nama pengguna dan kata sandi."""

    url: str
    info: StreamInfo
    source: str


@dataclass(frozen=True)
class Attempt:
    source: str
    url: str
    outcome: str


@dataclass(frozen=True)
class CheckResult:
    """Hasil cek satu kamera. Tidak menyimpan kata sandi, hanya tanda apakah kata sandi dipakai."""

    ip: str
    user: str | None
    has_password: bool
    onvif: OnvifReport | None
    onvif_problem: str
    onvif_url: str | None
    main: FoundStream | None
    small: FoundStream | None
    attempts: tuple[Attempt, ...]
    auth_failed: bool


def ascii_safe(text: str) -> str:
    """Nama dari kamera bisa berisi huruf yang tidak bisa dicetak konsol Windows; ganti dengan tanda tanya."""
    return text.encode("ascii", "replace").decode("ascii")


def port_reachable(ip: str, port: int, timeout: float = PORT_SECONDS) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def open_ports(ip: str, ports: Iterable[int], port_fn: Callable[[str, int], bool] = port_reachable) -> set[int]:
    """Periksa beberapa port sekaligus supaya pengguna tidak menunggu lama. Tiap nomor diperiksa sekali."""
    wanted = list(dict.fromkeys(ports))
    if not wanted:
        return set()
    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        answers = list(pool.map(lambda port: port_fn(ip, port), wanted))
    return {port for port, is_open in zip(wanted, answers) if is_open}


def _stream_url(ip: str, port: int | None, tail: str) -> str:
    return f"rtsp://{ip}{'' if port is None else f':{port}'}{tail}"


def _try(
    probe_fn: Callable[..., StreamInfo], url: str, user: str | None, password: str | None
) -> tuple[str, StreamInfo | None]:
    try:
        return "ok", probe_fn(with_credentials(url, user, password), PROBE_SECONDS)
    except ProbeError as exc:
        LOG.debug("Alamat %s: %s", url, exc)
        return exc.reason, None


def _pixels(stream: FoundStream) -> int:
    return (stream.info.width or 0) * (stream.info.height or 0)


def _from_onvif(
    report: OnvifReport,
    ip: str,
    user: str | None,
    password: str | None,
    probe_fn: Callable[..., StreamInfo],
    attempts: list[Attempt],
) -> tuple[FoundStream | None, FoundStream | None, bool]:
    """Coba alamat siaran yang dilaporkan kamera lewat ONVIF. Yang gambarnya terbesar menjadi siaran utama."""
    found: list[FoundStream] = []
    seen: set[str] = set()
    for profile in report.profiles[:MAX_ONVIF_PROFILES]:
        if not profile.stream_uri:
            continue
        try:
            parts = parse_rtsp_url(profile.stream_uri)
        except ValueError:
            continue
        # Kamera sering melaporkan alamat dengan IP lain; yang dipakai adalah IP yang ditunjuk pengguna.
        url = _stream_url(ip, parts.port, parts.tail)
        if url in seen:
            continue
        seen.add(url)
        outcome, info = _try(probe_fn, url, user, password)
        attempts.append(Attempt(ONVIF_SOURCE, url, outcome))
        if outcome == "auth":
            return None, None, True
        if info is not None:
            found.append(FoundStream(url, info, ONVIF_SOURCE))
    if not found:
        return None, None, False
    main = max(found, key=_pixels)
    small = min(found, key=_pixels)
    return main, (small if _pixels(small) < _pixels(main) else None), False


def _from_guesses(
    candidates: Sequence[Candidate],
    reachable: set[int],
    ip: str,
    user: str | None,
    password: str | None,
    probe_fn: Callable[..., StreamInfo],
    attempts: list[Attempt],
) -> tuple[FoundStream | None, FoundStream | None, bool]:
    """Coba pola alamat tiap merek sampai satu siaran utama terbaca. Berhenti di penolakan akun yang pertama."""
    for candidate in candidates:
        url = _stream_url(ip, candidate.port, candidate.main_path)
        if candidate.port not in reachable:
            attempts.append(Attempt(candidate.label, url, "port_closed"))
            continue
        outcome, info = _try(probe_fn, url, user, password)
        attempts.append(Attempt(candidate.label, url, outcome))
        if outcome == "auth":
            return None, None, True
        if info is None:
            continue
        main = FoundStream(url, info, candidate.label)
        small = None
        if candidate.small_path:
            small_url = _stream_url(ip, candidate.port, candidate.small_path)
            outcome, info = _try(probe_fn, small_url, user, password)
            attempts.append(Attempt(candidate.label, small_url, outcome))
            if info is not None:
                small = FoundStream(small_url, info, candidate.label)
        return main, small, False
    return None, None, False


def check_camera(
    ip: str,
    user: str | None = None,
    password: str | None = None,
    brand: str | None = None,
    candidates: Sequence[Candidate] | None = None,
    probe_fn: Callable[..., StreamInfo] = probe,
    port_fn: Callable[[str, int], bool] = port_reachable,
    onvif_fn: Callable[..., OnvifReport | None] = find_onvif,
    say: Callable[[str], None] = lambda text: None,
) -> CheckResult:
    """Periksa satu kamera di alamat `ip`. Hanya membaca: tidak mengubah kamera dan tidak menulis berkas."""
    register_secret(password)
    register_secret(quote(password, safe="") if password else None)
    if candidates is None:
        if brand is None:
            # Kamera tiruan hanya ada di komputer ini, jadi tidak ikut dicoba pada alamat kamera sungguhan.
            candidates = [item for key, item in BRAND_PATHS.items() if key != "tiruan" or ip.startswith("127.")]
        elif brand in BRAND_PATHS:
            candidates = [BRAND_PATHS[brand]]
        else:
            raise KitError(f"Merek '{brand}' tidak dikenal. Pilihannya: {', '.join(sorted(BRAND_PATHS))}.")
    say("Memeriksa port yang terbuka ...")
    reachable = open_ports(ip, [*COMMON_PORTS, *(candidate.port for candidate in candidates)], port_fn)

    say("Mencari ONVIF ...")
    report: OnvifReport | None = None
    problem, onvif_url = "not_found", None
    try:
        report = onvif_fn(ip, user, password, ports=[port for port in COMMON_PORTS if port in reachable])
        problem = "" if report is not None else "not_found"
    except OnvifError as exc:
        LOG.debug("ONVIF di %s: %s", ip, exc)
        problem, onvif_url = ("auth" if exc.kind == "auth" else "error"), exc.url

    say("Mencoba alamat siaran ...")
    attempts: list[Attempt] = []
    main: FoundStream | None = None
    small: FoundStream | None = None
    auth_failed = False
    if report is not None:
        main, small, auth_failed = _from_onvif(report, ip, user, password, probe_fn, attempts)
    if main is None and not auth_failed:
        main, small, auth_failed = _from_guesses(candidates, reachable, ip, user, password, probe_fn, attempts)
    return CheckResult(
        ip=ip,
        user=user,
        has_password=bool(password),
        onvif=report,
        onvif_problem=problem,
        onvif_url=report.url if report is not None else onvif_url,
        main=main,
        small=small,
        attempts=tuple(attempts),
        auth_failed=auth_failed,
    )


def onvif_setting(url: str) -> str:
    """Bentuk pendek untuk pengaturan.ini: http://ALAMAT:PORT bila jalurnya jalur ONVIF yang baku."""
    parts = urlsplit(url)
    path = "" if parts.path in ("", "/", DEVICE_PATH) else parts.path
    return f"{parts.scheme}://{parts.netloc}{path}"


def _span(seconds: float) -> str:
    seconds = abs(seconds)
    if seconds < 90:
        return f"{round(seconds)} detik"
    if seconds < 5400:
        return f"{round(seconds / 60)} menit"
    return f"{round(seconds / 3600)} jam"


def _row(title: str, text: str) -> str:
    return f"{title:<12} : {text}"


def _onvif_lines(result: CheckResult) -> list[str]:
    report = result.onvif
    if report is None:
        where = onvif_setting(result.onvif_url) if result.onvif_url else f"alamat {result.ip}"
        if result.onvif_problem == "auth":
            reason = "menolak nama pengguna atau kata sandi" if result.user else "meminta nama pengguna dan kata sandi"
            return [_row("ONVIF", f"ada di {where}, tetapi {reason}")]
        if result.onvif_problem == "error":
            return [_row("ONVIF", f"ada di {where}, tetapi jawabannya tidak bisa dibaca")]
        return [_row("ONVIF", "tidak ditemukan")]
    maker = " ".join(part for part in (report.manufacturer, report.model) if part) or "merek tidak disebut"
    firmware = f", firmware {report.firmware}" if report.firmware else ""
    offset = report.clock_offset_seconds
    clock = "sama dengan komputer ini" if abs(offset) < 5 else f"selisih {_span(offset)} dari komputer ini"
    return [
        _row("ONVIF", f"ditemukan di {onvif_setting(report.url)} ({maker}{firmware})"),
        _row("Gerak (PTZ)", "didukung" if report.has_ptz else "tidak didukung kamera ini"),
        _row("Jam kamera", clock),
    ]


def _stream_lines(title: str, stream: FoundStream | None) -> list[str]:
    if stream is None:
        return [_row(title, "tidak ditemukan")]
    origin = "alamat dari ONVIF" if stream.source == ONVIF_SOURCE else f"pola alamat {stream.source}"
    return [_row(title, describe(stream.info)), f"{'':<15}{stream.url} ({origin})"]


def _notes(result: CheckResult) -> list[str]:
    notes: list[str] = []
    main = result.main
    if main is None:
        if result.auth_failed and result.user:
            notes.append(
                "Kamera menolak nama pengguna atau kata sandi. Pemeriksaan dihentikan di penolakan pertama supaya "
                "kamera tidak mengunci akun. Periksa nama pengguna (--pengguna) dan kata sandinya, lalu ulangi."
            )
        elif result.auth_failed:
            notes.append(
                "Kamera meminta nama pengguna dan kata sandi. Ulangi tanpa --tanpa-sandi, lalu ketik kata sandinya "
                "saat ditanya."
            )
        elif all(attempt.outcome == "port_closed" for attempt in result.attempts):
            notes.append(
                "Tidak ada port siaran yang terbuka di alamat itu. Penyebab paling sering: RTSP atau ONVIF belum "
                "dinyalakan di aplikasi kamera. Periksa juga alamat IP-nya, dan pastikan kamera menyala serta satu "
                "jaringan dengan komputer ini."
            )
        else:
            notes.append(
                "Port siaran terbuka, tetapi pola alamat yang umum tidak cocok dengan kamera ini. Cari alamat RTSP "
                "kamera di buku panduan atau situs pembuatnya, lalu tulis sendiri di pengaturan.ini "
                "(contohnya ada di contoh/pengaturan.contoh.ini)."
            )
    else:
        if main.info.video_codec == "hevc":
            notes.append(
                "Siaran utama memakai H.265. Klip direkam apa adanya; sebagian HP lama tidak bisa memutar H.265. "
                "Bila klip tidak bisa diputar, ubah kamera ke H.264 lewat aplikasinya."
            )
        if main.info.has_b_frames:
            notes.append("Siaran utama memakai B-frame (jarang pada kamera CCTV). Perekaman tidak terpengaruh.")
        if main.info.audio_codec:
            notes.append("Kamera mengirim suara. Suara baru ikut direkam bila diisi: [rekam] suara = ya")
        if result.small is None:
            notes.append("Siaran kecil tidak ditemukan. Perekaman tetap jalan dengan siaran utama.")
        if result.onvif_problem == "not_found":
            notes.append(
                "ONVIF tidak ditemukan. Perekaman tidak membutuhkannya. Bila aplikasi kamera punya saklar ONVIF, "
                "nyalakan lalu ulangi supaya kamera dikenali lebih lengkap."
            )
    if result.onvif_problem == "auth":
        notes.append(
            "ONVIF menolak akun yang diberikan. Di banyak kamera, akun ONVIF dibuat terpisah di aplikasi kamera "
            "dan berbeda dari akun aplikasinya."
        )
    if result.onvif is not None and abs(result.onvif.clock_offset_seconds) >= BIG_CLOCK_OFFSET:
        notes.append(
            f"Jam kamera berbeda {_span(result.onvif.clock_offset_seconds)} dari komputer ini. Setel jam kamera "
            "lewat aplikasinya supaya tulisan jam di gambar cocok dengan jam klip."
        )
    return notes


def format_report(result: CheckResult) -> str:
    """Laporan untuk manusia. Tidak pernah memuat kata sandi: semua alamat ditulis tanpa nama pengguna dan kata sandi."""
    lines = [f"Laporan cek kamera {result.ip}", "-" * 40]
    lines += _onvif_lines(result)
    lines += _stream_lines("Siaran utama", result.main)
    lines += _stream_lines("Siaran kecil", result.small)
    if result.main is None and result.attempts:
        lines += ["", "Yang sudah dicoba:"]
        lines += [
            f"- {attempt.source}, {attempt.url}: {OUTCOME_TEXT.get(attempt.outcome, attempt.outcome)}"
            for attempt in result.attempts
        ]
    notes = _notes(result)
    if notes:
        lines += ["", "Catatan:"] + [f"- {note}" for note in notes]
    return ascii_safe("\n".join(lines))


def _section_lines(result: CheckResult, key: str, name: str, secret: str | None) -> list[str]:
    if result.main is None:
        raise KitError("Siaran kamera belum ditemukan, jadi belum ada yang bisa ditulis ke pengaturan.")
    if not CAMERA_KEY_RE.match(key):
        raise KitError(
            "Nama kamera hanya boleh huruf kecil dan angka, diawali huruf, paling banyak 20 karakter. Contoh: depan"
        )
    lines = [
        f"[kamera.{key}]",
        f"nama = {name}",
        f"rtsp_utama = {with_credentials(result.main.url, result.user, secret)}",
    ]
    if result.small is not None:
        lines.append(f"rtsp_kecil = {with_credentials(result.small.url, result.user, secret)}")
    if result.onvif is not None:
        lines.append(f"onvif = {onvif_setting(result.onvif.url)}")
        if result.user:
            lines.append(f"onvif_pengguna = {result.user}")
        if secret:
            lines.append(f"onvif_sandi = {secret}")
    return lines


def config_snippet(result: CheckResult, key: str, name: str) -> str:
    """Potongan pengaturan untuk ditempel sendiri. Kata sandi diganti tulisan KATASANDI."""
    return "\n".join(_section_lines(result, key, name, PLACEHOLDER if result.has_password else None))


def save_camera(
    config_path: str | Path,
    result: CheckResult,
    key: str,
    name: str,
    password: str | None = None,
    example_path: Path = EXAMPLE_FILE,
) -> Path:
    """Tambahkan bagian [kamera.<key>] di akhir pengaturan.ini. Baris lain di berkas itu tidak diubah.

    Kata sandi di alamat RTSP ditulis dengan kode persen. Bila berkasnya belum ada, berkas dibuat dari contoh.
    """
    path = Path(config_path)
    secret = password if result.has_password else None
    lines = _section_lines(result, key, name, secret)
    if secret and result.onvif is not None:
        # onvif_sandi ditulis apa adanya, dan pembaca pengaturan membuang spasi di tepi serta mengisi ${NAMA}.
        if secret != secret.strip() or ENV_RE.search(secret) or "\n" in secret or "\r" in secret:
            raise KitError(
                "Kata sandi ini tidak bisa ditulis ke pengaturan.ini karena diawali atau diakhiri spasi, atau memuat "
                "tulisan berbentuk ${...}. Ganti kata sandi kamera lewat aplikasinya, lalu ulangi."
            )
    try:
        if path.is_file():
            original = path.read_bytes()
        elif example_path.is_file():
            original = example_path.read_bytes()
        else:
            original = b""
        text = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise KitError(
            f"Berkas {path.name} harus disimpan dengan pengodean UTF-8. "
            "Di Notepad: pilih Simpan Sebagai, lalu pada pilihan Encoding pilih UTF-8."
        ) from None
    except OSError as exc:
        raise KitError(f"Berkas {path} tidak bisa dibaca ({exc.strerror or exc}).") from None
    if re.search(rf"^[ \t]*\[\s*kamera\.{re.escape(key)}\s*\]", text, re.IGNORECASE | re.MULTILINE):
        raise KitError(
            f"Bagian [kamera.{key}] sudah ada di {path.name}. Pilih nama lain dengan --nama, misalnya --nama belakang, "
            "atau hapus dulu bagian lama itu dari berkasnya."
        )
    newline = "\r\n" if "\r\n" in text else "\n"
    gap = "" if not text or text.endswith(("\n", "\r")) else newline
    addition = (gap + newline + newline.join([SAVE_NOTE, *lines]) + newline).encode("utf-8")
    try:
        if path.is_file():
            # Hanya menambah di akhir: isi lama tidak ditulis ulang, jadi tidak bisa rusak di tengah jalan.
            with open(path, "ab") as handle:
                handle.write(addition)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original + addition)
    except OSError as exc:
        raise KitError(
            f"Berkas {path} tidak bisa ditulisi ({exc.strerror or exc}). Tutup dulu bila sedang dibuka program lain."
        ) from None
    return path
