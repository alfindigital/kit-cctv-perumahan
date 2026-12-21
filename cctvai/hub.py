"""MediaMTX lokal sebagai satu pintu: semua modul membaca kamera dari rtsp://127.0.0.1:6665/<kamera>."""
from __future__ import annotations

import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .config import CameraConfig
from .errors import KitError
from .probe import ProbeError, StreamInfo, probe
from .procs import ManagedProcess
from .tools import find_mediamtx

# Port hub di 127.0.0.1 untuk RTSP dan untuk permintaan sambungan WebRTC (WHEP, lewat HTTP). Hub tidak memakai kata
# sandi, dan halaman web jahat bisa mengarahkan namanya ke 127.0.0.1 (DNS rebinding) lalu meminta tayangan lewat WHEP,
# atau lewat RTSP di dalam HTTP yang juga dilayani MediaMTX di port RTSP-nya. Karena itu keduanya sengaja memakai
# port yang selalu ditolak browser. Browser pembeli lewat dashboard, yang memeriksa nama host.
# Keduanya juga tercatat di config.HUB_PORTS.
HUB_RTSP_PORT = 6665
HUB_WEBRTC_PORT = 6669
# Media WebRTC lewat UDP: tidak bisa dipakai tanpa jawaban dari port WHEP lebih dulu.
HUB_WEBRTC_UDP_PORT = 8189
SMALL_SUFFIX = "-kecil"
WEB_SUFFIX = "-web"
# Di MediaMTX, jalur bernama "all" berlaku untuk semua jalur, jadi tidak boleh dipakai sebagai nama kamera.
RESERVED_KEYS = frozenset({"all"})
CONFIG_TEMPLATE = """# Dibuat otomatis oleh cctvai. Berkas ini ditulis ulang setiap kali program dinyalakan.
# Alamat kamera TIDAK ditulis di sini: program mengirimnya ke MediaMTX lewat variabel lingkungan.
logLevel: info
logDestinations: [stdout]
api: false
metrics: false
pprof: false
playback: false
rtsp: true
rtspTransports: [tcp]
rtspAddress: 127.0.0.1:{port}
rtmp: false
hls: false
{webrtc}srt: false
moq: false
pathDefaults:
  rtspTransport: tcp
"""
WEBRTC_OFF = "webrtc: false\n"
# Halaman dan API MediaMTX tidak pernah dibuka ke jaringan: browser meminta sambungan lewat dashboard.
# Mode LAN hanya membuka port media (UDP) supaya gambar bisa sampai ke perangkat lain.
WEBRTC_TEMPLATE = """webrtc: true
webrtcAddress: 127.0.0.1:{http_port}
webrtcEncryption: false
webrtcAllowOrigins: []
webrtcLocalUDPAddress: {udp_address}
webrtcLocalTCPAddress: ""
webrtcIPsFromInterfaces: {from_interfaces}
webrtcAdditionalHosts: [127.0.0.1]
"""
BUSY_HINT = (
    "Mungkin cctvai masih berjalan di jendela lain, atau ada sisa proses mediamtx.exe (tutup lewat Task Manager). "
    "Setelah itu coba lagi."
)


@dataclass(frozen=True)
class WebrtcOptions:
    http_port: int = HUB_WEBRTC_PORT
    udp_port: int = HUB_WEBRTC_UDP_PORT
    lan: bool = False

    @property
    def udp_host(self) -> str:
        return "" if self.lan else "127.0.0.1"


def path_name(camera_key: str, small: bool = False) -> str:
    return camera_key + SMALL_SUFFIX if small else camera_key


def local_url(camera_key: str, small: bool = False, port: int = HUB_RTSP_PORT) -> str:
    return f"rtsp://127.0.0.1:{port}/{path_name(camera_key, small)}"


def web_path(camera_key: str) -> str:
    """Jalur berisi salinan H.264 untuk browser, hanya terisi bila siaran kamera tidak bisa diputar langsung."""
    return camera_key + WEB_SUFFIX


def whep_url(path: str, port: int = HUB_WEBRTC_PORT) -> str:
    return f"http://127.0.0.1:{port}/{path}/whep"


def small_or_main_url(camera: CameraConfig, port: int = HUB_RTSP_PORT) -> str:
    """Siaran untuk deteksi: siaran kecil bila kameranya punya, kalau tidak siaran utama."""
    return local_url(camera.key, small=bool(camera.rtsp_small), port=port)


def source_environment(cameras: Iterable[CameraConfig], web: bool = False) -> dict[str, str]:
    """Alamat kamera (berisi kata sandi) untuk MediaMTX, sebagai variabel lingkungan dan bukan isi berkas.

    Dengan web=True, setiap kamera juga diberi jalur <kamera>-web yang menunggu kiriman dari FFmpeg.
    """
    env: dict[str, str] = {}
    for camera in cameras:
        if camera.key in RESERVED_KEYS:
            raise KitError(
                f"Nama kamera '{camera.key}' punya arti khusus di MediaMTX. Ganti judul bagian "
                f"[kamera.{camera.key}] di pengaturan.ini dengan nama lain, misalnya [kamera.depan]."
            )
        env[f"MTX_PATHS_{path_name(camera.key).upper()}_SOURCE"] = camera.rtsp_main
        if camera.rtsp_small:
            env[f"MTX_PATHS_{path_name(camera.key, small=True).upper()}_SOURCE"] = camera.rtsp_small
        if web:
            env[f"MTX_PATHS_{web_path(camera.key).upper()}_SOURCE"] = "publisher"
    return env


def clean_environment() -> dict[str, str]:
    """Salinan variabel lingkungan tanpa sisa MTX_*, supaya pengaturan MediaMTX lama tidak ikut terbawa."""
    return {name: value for name, value in os.environ.items() if not name.upper().startswith("MTX_")}


def write_config(data_dir: Path, port: int = HUB_RTSP_PORT, webrtc: WebrtcOptions | None = None) -> Path:
    folder = data_dir / "hub"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "mediamtx.yml"
    section = WEBRTC_OFF
    if webrtc is not None:
        section = WEBRTC_TEMPLATE.format(
            http_port=webrtc.http_port,
            udp_address=f"{webrtc.udp_host}:{webrtc.udp_port}",
            from_interfaces="true" if webrtc.lan else "false",
        )
    path.write_text(CONFIG_TEMPLATE.format(port=port, webrtc=section), encoding="utf-8")
    return path


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
        check.settimeout(0.5)
        return check.connect_ex((host, port)) == 0


def udp_port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as check:
        try:
            check.bind((host, port))
        except OSError:
            return False
        return True


def wait_port(port: int, timeout: float = 10.0, host: str = "127.0.0.1") -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(port, host):
            return True
        time.sleep(0.2)
    return False


def wait_stream(url: str, timeout: float = 20.0, probe_fn: Callable[..., StreamInfo] = probe) -> StreamInfo:
    """Tunggu sampai sebuah siaran bisa dibaca. Menaikkan KitError bila sampai batas waktu belum juga ada."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return probe_fn(url, 5.0)
        except ProbeError as exc:
            if time.monotonic() >= deadline:
                raise KitError(f"Siaran belum tersedia setelah {timeout:g} detik. {exc}") from None
            time.sleep(0.5)


def start_hub(
    data_dir: Path,
    cameras: Iterable[CameraConfig],
    port: int = HUB_RTSP_PORT,
    mediamtx: str | None = None,
    webrtc: WebrtcOptions | None = None,
) -> ManagedProcess:
    """Nyalakan MediaMTX lokal. Hub yang menyala sebelum kamera hidup akan menyambung sendiri.

    Dengan webrtc, hub juga melayani tayangan untuk browser (dipakai dashboard).
    """
    busy = [f"Port {port}"] if port_open(port) else []
    if webrtc is not None:
        if port_open(webrtc.http_port):
            busy.append(f"Port {webrtc.http_port}")
        if not udp_port_free(webrtc.udp_port, webrtc.udp_host):
            busy.append(f"Port UDP {webrtc.udp_port}")
    if busy:
        raise KitError(f"{' dan '.join(busy)} di komputer ini sedang dipakai program lain. {BUSY_HINT}")
    env = clean_environment()
    env.update(source_environment(cameras, web=webrtc is not None))
    executable = mediamtx or find_mediamtx(data_dir)
    config = write_config(data_dir, port, webrtc)
    process = ManagedProcess("hub", [executable, str(config)], env=env)
    process.start()
    ports = [port] if webrtc is None else [port, webrtc.http_port]
    try:
        ready = all(wait_port(each, 15.0) for each in ports)
    except BaseException:  # Ctrl+C saat menunggu: MediaMTX yang sudah menyala tidak boleh tertinggal
        process.stop()
        raise
    if not ready:
        process.stop()
        raise KitError(
            "MediaMTX tidak mau menyala. Untuk melihat sebabnya, jalankan ulang dengan catatan rinci: "
            "python -m cctvai --rinci <perintah>"
        )
    return process
