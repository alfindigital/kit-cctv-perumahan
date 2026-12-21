"""Membaca dan memeriksa pengaturan.ini. Semua pesan galat ditulis untuk orang awam."""
from __future__ import annotations

import configparser
import difflib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping
from urllib.parse import quote, unquote, urlsplit

from .errors import KitError
from .redact import register_secret

DEFAULT_DATA_DIR = "data"
EXAMPLE_RTSP = "rtsp://admin:KATASANDI@192.168.1.50:8554/Streaming/Channels/101"
CAMERA_KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,19}$")
TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")
ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
HOST_PORT_RE = re.compile(r"^(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::(?P<port>\d{1,5}))?$")
ONVIF_URL_RE = re.compile(r"^https?://[^/\s:@]+(:\d{1,5})?(/\S*)?$")
TRUE_WORDS = {"ya", "yes", "true", "1", "on"}
FALSE_WORDS = {"tidak", "no", "false", "0", "off"}
MODEL_CHOICES = ("ringan", "akurat")
# Kelas model bawaan yang boleh dijadikan kejadian. Hewan dikenali juga, tetapi tidak dijadikan kejadian.
BUILTIN_CLASSES = ("orang", "mobil", "motor")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,19}$")
HOURS_RE = re.compile(r"^(\d{1,2})[:.](\d{2})\s*-\s*(\d{1,2})[:.](\d{2})$")
DEFAULT_CLOSED_HOURS = (21 * 60, 6 * 60)
PASSWORD_RE = re.compile(r"^[\x21-\x7e]{8,64}$")
RECAP_TIME_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")
DEFAULT_RECAP_MINUTES = 22 * 60
# Alamat komputer sendiri: hanya ini yang boleh dihubungi tanpa enkripsi (http).
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
# Port yang dipakai hub di komputer ini (lihat cctvai.hub). Dashboard tidak boleh memakai port yang sama.
HUB_PORTS = (6665, 6669)
SPECIAL_HINT = (
    "nama pengguna atau kata sandi berisi karakter khusus. Tulis dengan kode persen "
    "(@ menjadi %40, : menjadi %3A, / menjadi %2F, # menjadi %23, ? menjadi %3F, spasi menjadi %20), "
    "atau biarkan program menuliskannya: python -m cctvai cek --ip ALAMAT-KAMERA --simpan"
)

KNOWN_KEYS: dict[str, frozenset[str]] = {
    "umum": frozenset({"folder_data"}),
    "telegram": frozenset({"token", "chat_pemilik", "chat_arsip", "chat_alarm", "chat_rekap"}),
    "kamera": frozenset({"nama", "rtsp_utama", "rtsp_kecil", "onvif", "onvif_pengguna", "onvif_sandi", "zona"}),
    "rekam": frozenset({"durasi_klip_detik", "mode_unggah", "simpan_lokal_jam", "sisa_disk_min_gb", "suara"}),
    "deteksi": frozenset(
        {"model", "fps", "ambang", "kelas", "jam_tutup", "jeda_alarm_detik", "model_khusus", "kelas_khusus"}
    ),
    "rekap": frozenset({"jam", "durasi_maks_detik"}),
    "ai": frozenset({"url", "model", "kunci_api"}),
    "dashboard": frozenset({"port", "buka_ke_lan", "kata_sandi"}),
}
LATER_SECTIONS = ("deteksi", "rekap", "ai", "dashboard")


class ConfigError(KitError):
    """Kumpulan hal yang perlu dibetulkan di berkas pengaturan."""

    def __init__(self, problems: list[str], path: Path | None = None) -> None:
        self.problems = list(problems)
        name = f" {path.name}" if path is not None else ""
        lines = [f"Berkas pengaturan{name} belum benar ({len(self.problems)} hal):"]
        lines += [f"- {problem}" for problem in self.problems]
        super().__init__("\n".join(lines))


@dataclass(frozen=True)
class RtspParts:
    scheme: str
    user: str | None
    password: str | None
    host: str
    port: int | None
    tail: str


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    chat_owner: int | None
    chat_archive: int | None
    chat_alarm: int | None
    chat_recap: int | None


@dataclass(frozen=True)
class CameraConfig:
    key: str
    name: str
    rtsp_main: str
    rtsp_small: str | None = None
    onvif_url: str | None = None
    onvif_user: str | None = None
    onvif_password: str | None = None
    zone: tuple[float, float, float, float] = (0.0, 0.0, 100.0, 100.0)


@dataclass(frozen=True)
class RecordConfig:
    clip_seconds: int = 60
    upload_mode: str = "semua"
    keep_local_hours: int = 24
    min_free_gb: float = 5.0
    audio: bool = False


@dataclass(frozen=True)
class DetectConfig:
    model: str = "ringan"
    fps: float = 2.0
    threshold: float = 0.5
    # Kelas yang dijadikan kejadian.
    classes: tuple[str, ...] = BUILTIN_CLASSES
    # Jam tutup sebagai menit sejak tengah malam (mulai, selesai). None berarti tidak ada jam tutup.
    closed_hours: tuple[int, int] | None = DEFAULT_CLOSED_HOURS
    alarm_gap_seconds: int = 120
    custom_model: Path | None = None
    # Nama semua kelas model khusus, berurutan seperti saat model itu dilatih.
    custom_classes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DashboardConfig:
    port: int = 8080
    lan: bool = False
    password: str = ""


@dataclass(frozen=True)
class RecapConfig:
    # Jam rekap harian sebagai menit sejak tengah malam.
    at_minutes: int = DEFAULT_RECAP_MINUTES
    max_seconds: int = 60


@dataclass(frozen=True)
class AiConfig:
    url: str = ""
    model: str = ""
    api_key: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.model)


@dataclass(frozen=True)
class Config:
    path: Path
    data_dir: Path
    telegram: TelegramConfig
    cameras: tuple[CameraConfig, ...]
    record: RecordConfig
    later: Mapping[str, Mapping[str, str]]
    detect: DetectConfig = DetectConfig()
    dashboard: DashboardConfig = DashboardConfig()
    recap: RecapConfig = RecapConfig()
    ai: AiConfig = AiConfig()

    @property
    def alarm_chat(self) -> int | None:
        """Tujuan alarm: chat_alarm, atau chat_pemilik bila chat_alarm kosong."""
        if self.telegram.chat_alarm is not None:
            return self.telegram.chat_alarm
        return self.telegram.chat_owner

    @property
    def recap_chat(self) -> int | None:
        """Tujuan rekap: chat_rekap, atau chat_pemilik bila chat_rekap kosong."""
        if self.telegram.chat_recap is not None:
            return self.telegram.chat_recap
        return self.telegram.chat_owner

    @property
    def archive_chat(self) -> int | None:
        """Tujuan klip: chat_arsip, atau chat_pemilik bila chat_arsip kosong."""
        if self.telegram.chat_archive is not None:
            return self.telegram.chat_archive
        return self.telegram.chat_owner

    def require_cameras(self) -> None:
        if not self.cameras:
            raise KitError(
                "Belum ada kamera di pengaturan. Tambahkan dengan: python -m cctvai cek --ip ALAMAT-KAMERA --simpan"
            )

    def require_owner(self) -> None:
        if self.telegram.chat_owner is None:
            raise KitError(
                "Pengaturan [telegram] chat_pemilik belum diisi. Pemilik menerima alarm dan rekap serta boleh "
                "memberi perintah ke bot. Cari ID chat Anda dengan: python -m cctvai telegram-id, "
                "lalu isikan ke chat_pemilik."
            )

    def require_telegram(self) -> None:
        missing = []
        if not self.telegram.token:
            missing.append("[telegram] token (dari @BotFather)")
        if self.archive_chat is None:
            missing.append("[telegram] chat_arsip atau chat_pemilik (lihat dengan: python -m cctvai telegram-id)")
        if missing:
            raise KitError("Pengaturan Telegram belum lengkap, isi dulu: " + "; ".join(missing))


def parse_rtsp_url(url: str) -> RtspParts:
    """Urai alamat RTSP. Menaikkan ValueError berisi alasan dalam bahasa awam (tanpa mengulang alamatnya)."""
    if any(char.isspace() for char in url):
        raise ValueError("alamat tidak boleh berisi spasi (spasi di kata sandi ditulis %20)")
    match = re.match(r"^(rtsps?)://(.+)$", url, re.IGNORECASE)
    if not match:
        raise ValueError(f"harus diawali rtsp:// , contoh {EXAMPLE_RTSP}")
    scheme, rest = match.group(1).lower(), match.group(2)
    cut = re.search(r"[/?#]", rest)
    authority = rest if cut is None else rest[: cut.start()]
    tail = "" if cut is None else rest[cut.start():]
    user = password = None
    host_port = authority
    if "@" in authority:
        if authority.count("@") > 1:
            raise ValueError(SPECIAL_HINT)
        user_info, host_port = authority.split("@", 1)
        if BAD_PERCENT_RE.search(user_info):
            raise ValueError("tanda persen di nama pengguna atau kata sandi harus ditulis %25")
        raw_user, colon, raw_password = user_info.partition(":")
        user = unquote(raw_user) or None
        password = unquote(raw_password) if colon else None
    elif "@" in tail:
        raise ValueError(SPECIAL_HINT)
    found = HOST_PORT_RE.match(host_port)
    if not found:
        raise ValueError(f"alamat kamera tidak dikenali, contoh yang benar: {EXAMPLE_RTSP}")
    port = int(found.group("port")) if found.group("port") else None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("nomor port harus antara 1 dan 65535")
    return RtspParts(scheme, user, password, found.group("host"), port, tail)


def with_credentials(url: str, user: str | None, password: str | None) -> str:
    """Pasang (atau lepas) nama pengguna dan kata sandi pada alamat RTSP, dengan kode persen yang benar."""
    parts = parse_rtsp_url(url)
    port = f":{parts.port}" if parts.port is not None else ""
    login = ""
    if user:
        login = quote(user, safe="")
        if password:
            login += ":" + quote(password, safe="")
        login += "@"
    return f"{parts.scheme}://{login}{parts.host}{port}{parts.tail}"


class _Section:
    """Pembaca satu bagian pengaturan; setiap kesalahan dicatat, bukan langsung menghentikan program."""

    def __init__(self, name: str, values: Mapping[str, str], problems: list[str]) -> None:
        self.name = name
        self.values = values
        self.problems = problems

    def problem(self, key: str, message: str) -> None:
        self.problems.append(f"[{self.name}] {key}: {message}")

    def text(self, key: str, default: str = "") -> str:
        return self.values.get(key, "") or default

    def integer(self, key: str, default: int, low: int, high: int) -> int:
        raw = self.values.get(key, "")
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            self.problem(key, f"harus angka bulat antara {low} dan {high}, contoh {default}")
            return default
        if not low <= value <= high:
            self.problem(key, f"harus antara {low} dan {high}, contoh {default}")
            return default
        return value

    def number(self, key: str, default: float, low: float, high: float) -> float:
        raw = self.values.get(key, "")
        if not raw:
            return default
        try:
            value = float(raw.replace(",", "."))
        except ValueError:
            self.problem(key, f"harus angka antara {low:g} dan {high:g}, contoh {default:g}")
            return default
        if not low <= value <= high:
            self.problem(key, f"harus antara {low:g} dan {high:g}, contoh {default:g}")
            return default
        return value

    def boolean(self, key: str, default: bool) -> bool:
        raw = self.values.get(key, "").lower()
        if not raw:
            return default
        if raw in TRUE_WORDS:
            return True
        if raw in FALSE_WORDS:
            return False
        self.problem(key, "isi dengan ya atau tidak")
        return default

    def choice(self, key: str, default: str, options: tuple[str, ...]) -> str:
        raw = self.values.get(key, "").lower()
        if not raw:
            return default
        if raw in options:
            return raw
        self.problem(key, "pilihannya hanya: " + ", ".join(options))
        return default

    def chat(self, key: str) -> int | None:
        raw = self.values.get(key, "")
        if not raw:
            return None
        if re.fullmatch(r"-?\d{1,20}", raw):
            return int(raw)
        self.problem(
            key,
            "harus angka ID chat (boleh diawali tanda minus), contoh 123456789. "
            "Lihat ID Anda dengan: python -m cctvai telegram-id",
        )
        return None


def _suggest(word: str, options: Iterable[str]) -> str:
    close = difflib.get_close_matches(word, sorted(options), n=1, cutoff=0.6)
    return f" Mungkin maksud Anda '{close[0]}'?" if close else ""


def _read_parser(path: Path) -> configparser.ConfigParser:
    if not path.is_file():
        raise KitError(
            f"Berkas pengaturan tidak ditemukan: {path}. "
            "Salin contoh/pengaturan.contoh.ini menjadi pengaturan.ini lalu isi."
        )
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise KitError(
            f"Berkas {path.name} harus disimpan dengan pengodean UTF-8. "
            "Di Notepad: pilih Simpan Sebagai, lalu pada pilihan Encoding pilih UTF-8."
        ) from None
    parser = configparser.ConfigParser(interpolation=None, strict=True, empty_lines_in_values=False)
    try:
        parser.read_string(text, source=path.name)
    except configparser.MissingSectionHeaderError as exc:
        message = f"baris {exc.lineno}: ada isian sebelum judul bagian. Setiap isian harus berada di bawah judul bagian seperti [telegram]."
        raise ConfigError([message], path) from None
    except configparser.DuplicateSectionError as exc:
        raise ConfigError([f"baris {exc.lineno}: bagian [{exc.section}] tertulis dua kali."], path) from None
    except configparser.DuplicateOptionError as exc:
        message = f"baris {exc.lineno}: kunci '{exc.option}' tertulis dua kali di bagian [{exc.section}]."
        raise ConfigError([message], path) from None
    except configparser.ParsingError as exc:
        numbers = ", ".join(str(number) for number, _ in exc.errors)
        raise ConfigError([f"baris {numbers}: tidak bisa dibaca. Setiap isian berbentuk kunci = nilai."], path) from None
    return parser


def _substitute(value: str, env: Mapping[str, str], where: str, problems: list[str]) -> str:
    missing: list[str] = []

    def replace(found: re.Match[str]) -> str:
        name = found.group(1)
        if not env.get(name):
            missing.append(name)
            return ""
        return env[name]

    result = ENV_RE.sub(replace, value)
    for name in missing:
        problems.append(f"{where}: memakai ${{{name}}}, tetapi variabel lingkungan {name} belum diisi di komputer ini.")
    return result


def _collect(
    parser: configparser.ConfigParser, env: Mapping[str, str], problems: list[str]
) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    for raw_name in parser.sections():
        name = raw_name.strip().lower()
        family = "kamera" if name.startswith("kamera.") else name
        if family not in KNOWN_KEYS or name == "kamera":
            options = [key for key in KNOWN_KEYS if key != "kamera"] + ["kamera.depan"]
            problems.append(f"bagian [{raw_name}] tidak dikenal.{_suggest(name, options)}")
            continue
        if name in sections:
            problems.append(f"bagian [{raw_name}] tertulis dua kali (huruf besar dan kecil dianggap sama).")
            continue
        values: dict[str, str] = {}
        for key, raw_value in parser.items(raw_name):
            if key not in KNOWN_KEYS[family]:
                problems.append(f"[{name}] {key}: kunci ini tidak dikenal.{_suggest(key, KNOWN_KEYS[family])}")
                continue
            value = (raw_value or "").strip()
            if "\n" in value:
                problems.append(
                    f"[{name}] {key}: nilainya terbaca lebih dari satu baris. "
                    "Setiap baris isian harus mulai dari tepi kiri, tanpa spasi di depan."
                )
                continue
            values[key] = _substitute(value, env, f"[{name}] {key}", problems)
        sections[name] = values
    return sections


def _rtsp(section: _Section, key: str, required: bool) -> str | None:
    value = section.text(key)
    if not value:
        if required:
            section.problem(key, f"wajib diisi, contoh {EXAMPLE_RTSP}")
        return None
    try:
        parts = parse_rtsp_url(value)
    except ValueError as exc:
        section.problem(key, str(exc))
        return None
    if parts.password:
        register_secret(parts.password)
        register_secret(quote(parts.password, safe=""))
    return value


def _zone(section: _Section) -> tuple[float, float, float, float]:
    default = (0.0, 0.0, 100.0, 100.0)
    raw = section.text("zona")
    if not raw:
        return default
    try:
        left, top, right, bottom = (float(part.strip()) for part in raw.split(","))
    except ValueError:
        section.problem("zona", "isi empat angka persen dipisah koma: kiri, atas, kanan, bawah. Contoh 0,0,100,100")
        return default
    if not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
        section.problem("zona", "angka harus 0 sampai 100, kiri lebih kecil dari kanan, atas lebih kecil dari bawah")
        return default
    return (left, top, right, bottom)


def _camera(name: str, values: Mapping[str, str], problems: list[str]) -> CameraConfig | None:
    key = name.split(".", 1)[1]
    if not CAMERA_KEY_RE.match(key):
        problems.append(
            f"bagian [{name}]: nama kamera hanya boleh huruf kecil dan angka, diawali huruf, "
            "paling banyak 20 karakter. Contoh: [kamera.depan]"
        )
        return None
    section = _Section(name, values, problems)
    main = _rtsp(section, "rtsp_utama", required=True)
    small = _rtsp(section, "rtsp_kecil", required=False)
    onvif = section.text("onvif")
    if onvif and not ONVIF_URL_RE.match(onvif):
        section.problem("onvif", "harus berbentuk http://ALAMAT:PORT, contoh http://192.168.1.50:8000")
        onvif = ""
    register_secret(section.text("onvif_sandi"))
    zone = _zone(section)
    if main is None:
        return None
    return CameraConfig(
        key=key,
        name=section.text("nama", key.capitalize()),
        rtsp_main=main,
        rtsp_small=small,
        onvif_url=onvif or None,
        onvif_user=section.text("onvif_pengguna") or None,
        onvif_password=section.text("onvif_sandi") or None,
        zone=zone,
    )


def _labels(section: _Section, key: str) -> tuple[str, ...] | None:
    """Daftar nama dipisah koma, huruf kecil, tanpa pengulangan. None bila kuncinya tidak ditulis sama sekali."""
    if key not in section.values:
        return None
    names: list[str] = []
    for part in section.values[key].split(","):
        name = part.strip().lower()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _closed_hours(section: _Section) -> tuple[int, int] | None:
    if "jam_tutup" not in section.values:
        return DEFAULT_CLOSED_HOURS
    raw = section.values["jam_tutup"]
    if not raw:
        return None
    found = HOURS_RE.match(raw)
    if found:
        start_hour, start_minute, end_hour, end_minute = (int(part) for part in found.groups())
        start, end = start_hour * 60 + start_minute, end_hour * 60 + end_minute
        if start_hour <= 23 and end_hour <= 23 and start_minute <= 59 and end_minute <= 59 and start != end:
            return (start, end)
    section.problem(
        "jam_tutup", "tulis jam mulai dan jam selesai, contoh 21:00-06:00. Kosongkan bila tidak ada jam tutup"
    )
    return DEFAULT_CLOSED_HOURS


def _detect(section: _Section, folder: Path) -> DetectConfig:
    raw_model = section.text("model_khusus")
    custom_model: Path | None = None
    custom = _labels(section, "kelas_khusus") or ()
    if raw_model and not raw_model.lower().endswith(".onnx"):
        section.problem("model_khusus", "harus berkas model berakhiran .onnx, contoh model/helm.onnx")
    elif raw_model:
        # Jalur relatif dihitung dari folder berkas pengaturan, sama seperti folder_data.
        custom_model = (folder / raw_model).resolve()
    wrong = [name for name in custom if not LABEL_RE.match(name)]
    if wrong:
        section.problem(
            "kelas_khusus",
            "nama kelas hanya huruf kecil, angka, dan garis bawah, diawali huruf, paling banyak 20 karakter. "
            "Yang salah: " + ", ".join(wrong),
        )
    elif custom_model is not None and not custom:
        section.problem(
            "kelas_khusus",
            "wajib diisi bila model_khusus dipakai: tulis nama kelas model itu berurutan, dipisah koma",
        )
    elif custom and not raw_model:
        section.problem("kelas_khusus", "hanya dipakai bersama model_khusus. Kosongkan, atau isi model_khusus")
    usable = custom_model is not None and bool(custom) and not wrong
    known = custom if usable else BUILTIN_CLASSES
    wanted = _labels(section, "kelas")
    if wanted is None:
        wanted = known
    elif not wanted:
        section.problem("kelas", "wajib diisi paling sedikit satu kelas, contoh: " + ", ".join(known))
        wanted = known
    elif raw_model and not usable:
        # Model khususnya sendiri belum benar; kelas baru bisa dicocokkan setelah itu dibetulkan.
        wanted = known
    else:
        unknown = [name for name in wanted if name not in known]
        if unknown:
            hint = " (hewan dikenali tetapi tidak dijadikan kejadian)" if "hewan" in unknown and not usable else ""
            section.problem(
                "kelas", f"tidak dikenal: {', '.join(unknown)}. Pilihannya hanya: {', '.join(known)}{hint}"
            )
            wanted = known
    return DetectConfig(
        model=section.choice("model", "ringan", MODEL_CHOICES),
        fps=section.number("fps", 2.0, 0.2, 10.0),
        threshold=section.number("ambang", 0.5, 0.05, 0.95),
        classes=tuple(wanted),
        closed_hours=_closed_hours(section),
        alarm_gap_seconds=section.integer("jeda_alarm_detik", 120, 10, 86400),
        custom_model=custom_model if usable else None,
        custom_classes=tuple(custom) if usable else (),
    )


def _dashboard(section: _Section) -> DashboardConfig:
    port = section.integer("port", 8080, 1024, 65535)
    if port in HUB_PORTS:
        section.problem("port", f"port {port} dipakai bagian lain dari program ini. Pilih port lain, contoh 8080")
        port = 8080
    lan = section.boolean("buka_ke_lan", False)
    password = section.text("kata_sandi")
    register_secret(password)
    if password and not PASSWORD_RE.match(password):
        section.problem(
            "kata_sandi", "harus 8 sampai 64 karakter berupa huruf, angka, dan tanda baca biasa, tanpa spasi"
        )
        password = ""
    elif lan and not password:
        section.problem(
            "kata_sandi",
            "wajib diisi (paling sedikit 8 karakter) bila buka_ke_lan = ya, supaya orang lain di jaringan "
            "yang sama tidak bisa membuka dashboard Anda",
        )
    return DashboardConfig(port=port, lan=lan, password=password)


def _recap(section: _Section) -> RecapConfig:
    at_minutes = DEFAULT_RECAP_MINUTES
    raw = section.text("jam")
    if raw:
        found = RECAP_TIME_RE.match(raw)
        if found and int(found.group(1)) <= 23 and int(found.group(2)) <= 59:
            at_minutes = int(found.group(1)) * 60 + int(found.group(2))
        else:
            section.problem("jam", "tulis jam rekap, contoh 22:00")
    return RecapConfig(at_minutes=at_minutes, max_seconds=section.integer("durasi_maks_detik", 60, 10, 300))


def _ai_host_is_local(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    local = {name.strip("[]") for name in LOCAL_HOSTS}
    return host.lower() in local


def _ai(section: _Section) -> AiConfig:
    url = section.text("url")
    model = section.text("model")
    api_key = section.text("kunci_api")
    register_secret(api_key)
    if not (url or model or api_key):
        return AiConfig()
    if not url:
        section.problem("url", "wajib diisi bila model atau kunci_api diisi, contoh https://api.contoh.id/v1")
        url = ""
    elif url.lower().startswith("https://"):
        pass
    elif url.lower().startswith("http://") and _ai_host_is_local(url):
        pass
    else:
        section.problem(
            "url",
            "harus diawali https:// supaya kunci API terkirim terenkripsi. "
            "http:// hanya boleh untuk program di komputer ini (localhost, 127.0.0.1, atau [::1])",
        )
        url = ""
    if url and not model:
        section.problem("model", "wajib diisi bila url diisi, tulis nama model dari penyedia AI Anda")
    return AiConfig(url=url, model=model, api_key=api_key)


def load_config(path: str | Path, environ: Mapping[str, str] | None = None) -> Config:
    """Muat pengaturan.ini. Semua kesalahan dikumpulkan lalu dilaporkan sekaligus lewat ConfigError."""
    path = Path(path).resolve()
    env = os.environ if environ is None else environ
    parser = _read_parser(path)
    problems: list[str] = []
    sections = _collect(parser, env, problems)

    general = _Section("umum", sections.get("umum", {}), problems)
    data_dir = (path.parent / general.text("folder_data", DEFAULT_DATA_DIR)).resolve()

    tele = _Section("telegram", sections.get("telegram", {}), problems)
    token = tele.text("token")
    register_secret(token)
    if token and not TOKEN_RE.match(token):
        tele.problem(
            "token",
            "bentuknya bukan token dari @BotFather (angka, titik dua, lalu huruf dan angka). Salin ulang dari @BotFather.",
        )
        token = ""
    telegram = TelegramConfig(
        token=token,
        chat_owner=tele.chat("chat_pemilik"),
        chat_archive=tele.chat("chat_arsip"),
        chat_alarm=tele.chat("chat_alarm"),
        chat_recap=tele.chat("chat_rekap"),
    )

    cameras: list[CameraConfig] = []
    for name, values in sections.items():
        if name.startswith("kamera."):
            camera = _camera(name, values, problems)
            if camera is not None:
                cameras.append(camera)

    rec = _Section("rekam", sections.get("rekam", {}), problems)
    record = RecordConfig(
        clip_seconds=rec.integer("durasi_klip_detik", 60, 10, 600),
        upload_mode=rec.choice("mode_unggah", "semua", ("semua", "kejadian")),
        keep_local_hours=rec.integer("simpan_lokal_jam", 24, 1, 720),
        min_free_gb=rec.number("sisa_disk_min_gb", 5.0, 0.5, 10000.0),
        audio=rec.boolean("suara", False),
    )

    detect = _detect(_Section("deteksi", sections.get("deteksi", {}), problems), path.parent)
    dashboard = _dashboard(_Section("dashboard", sections.get("dashboard", {}), problems))

    recap = _recap(_Section("rekap", sections.get("rekap", {}), problems))
    ai = _ai(_Section("ai", sections.get("ai", {}), problems))

    # Isi mentah keempat bagian tetap tersedia lewat later.
    later = {name: dict(sections.get(name, {})) for name in LATER_SECTIONS}

    if problems:
        raise ConfigError(problems, path)
    return Config(
        path=path,
        data_dir=data_dir,
        telegram=telegram,
        cameras=tuple(cameras),
        record=record,
        later=later,
        detect=detect,
        dashboard=dashboard,
        recap=recap,
        ai=ai,
    )


def _peek(config_path: str | Path, section: str, key: str, default: str) -> str:
    """Baca satu isian saja tanpa memeriksa isi lain. Berkas yang tidak ada atau tidak terbaca memberi nilai bawaan."""
    path = Path(config_path).resolve()
    value = default
    if path.is_file():
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(path.read_text(encoding="utf-8-sig"), source=path.name)
            for name in parser.sections():
                if name.strip().lower() == section:
                    value = parser.get(name, key, fallback=default).strip() or default
        except (configparser.Error, UnicodeDecodeError, OSError):
            value = default
    return value


def peek_data_dir(config_path: str | Path) -> Path:
    """Baca folder data saja, tanpa memeriksa isi lain (untuk perintah yang jalan sebelum pengaturan lengkap)."""
    path = Path(config_path).resolve()
    return (path.parent / _peek(path, "umum", "folder_data", DEFAULT_DATA_DIR)).resolve()


def peek_model(config_path: str | Path) -> str:
    """Baca pilihan model deteksi saja (untuk perintah pasang). Isi yang tidak dikenal dianggap model ringan."""
    value = _peek(config_path, "deteksi", "model", MODEL_CHOICES[0]).lower()
    return value if value in MODEL_CHOICES else MODEL_CHOICES[0]
