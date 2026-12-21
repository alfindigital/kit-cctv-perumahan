"""Kamera tiruan: FFmpeg menyiarkan pola uji atau sebuah berkas video lewat MediaMTX kedua, seolah-olah kamera sungguhan."""
from __future__ import annotations

import re
from pathlib import Path

from .config import with_credentials
from .errors import KitError
from .hub import clean_environment, port_open, wait_port
from .procs import ManagedProcess
from .tools import find_ffmpeg, find_mediamtx

SIM_RTSP_PORT = 9554
MAIN_PATH = "utama"
SMALL_PATH = "kecil"
# Video contoh bawaan kit: pola uji diselingi orang, mobil, dan motor. Sumbernya tercatat di NOTICE.md.
SAMPLE_VIDEO = Path(__file__).resolve().parents[1] / "contoh" / "video-contoh.mp4"
SAFE_USER_RE = re.compile(r"^[A-Za-z0-9]+$")
# MediaMTX hanya menerima karakter ini untuk kata sandi pengguna internalnya (uji 17 Des 2026).
SAFE_PASSWORD_RE = re.compile(r"^[A-Za-z0-9!$()*+.;<=>\[\]^_\-,@#&]+$")
CONFIG_TEMPLATE = """# Dibuat otomatis oleh cctvai untuk kamera tiruan. Kata sandi di sini hanya kata sandi latihan.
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
webrtc: false
srt: false
moq: false
{auth}paths:
  utama:
    source: publisher
  kecil:
    source: publisher
"""
AUTH_TEMPLATE = """authInternalUsers:
  - user: any
    pass:
    ips: []
    permissions:
      - action: publish
        path:
  - user: {user}
    pass: "{password}"
    ips: []
    permissions:
      - action: read
        path:
"""


def stream_urls(port: int = SIM_RTSP_PORT, user: str | None = None, password: str | None = None) -> tuple[str, str]:
    """Alamat siaran utama dan kecil kamera tiruan; kata sandi ditulis dengan kode persen."""
    base = f"rtsp://127.0.0.1:{port}/"
    return (with_credentials(base + MAIN_PATH, user, password), with_credentials(base + SMALL_PATH, user, password))


def write_config(data_dir: Path, port: int, read_user: str | None = None, read_password: str | None = None) -> Path:
    auth = ""
    if read_user or read_password:
        if not read_user or not read_password:
            raise KitError("Kamera tiruan: nama pengguna dan kata sandi diisi dua-duanya atau dikosongkan dua-duanya.")
        if not SAFE_USER_RE.match(read_user) or not SAFE_PASSWORD_RE.match(read_password):
            raise KitError(
                "Kamera tiruan: nama pengguna hanya huruf dan angka; kata sandi hanya huruf, angka, "
                "dan ! $ ( ) * + . ; < = > [ ] ^ _ - , @ # &"
            )
        auth = AUTH_TEMPLATE.format(user=read_user, password=read_password)
    folder = data_dir / "tiruan"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "mediamtx.yml"
    path.write_text(CONFIG_TEMPLATE.format(port=port, auth=auth), encoding="utf-8")
    return path


def build_publisher_command(
    ffmpeg: str, port: int, codec: str = "h264", audio: bool = False, fps: int = 15, video: Path | None = None
) -> list[str]:
    """Perintah FFmpeg: siaran 1280x720 (utama) dan 640x360 (kecil), tanpa B-frame seperti kamera murah.

    Tanpa video, isinya pola uji. Dengan video, berkas itu diputar berulang-ulang.
    """
    if codec not in ("h264", "h265"):
        raise KitError("Pilihan codec kamera tiruan hanya h264 atau h265.")
    command = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-re"]
    if video is None:
        command += ["-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate={fps}"]
        graph = "[0:v]split=2[besar][salin];[salin]scale=640:360[kecil]"
    else:
        command += ["-stream_loop", "-1", "-i", str(video)]
        # Video berukuran lain dipaskan tanpa mengubah bentuknya; sisa bidang diisi hitam.
        fit = "scale={0}:{1}:force_original_aspect_ratio=decrease,pad={0}:{1}:-1:-1,setsar=1"
        graph = (
            f"[0:v]fps={fps},split=2[asal][salin];"
            f"[asal]{fit.format(1280, 720)}[besar];[salin]{fit.format(640, 360)}[kecil]"
        )
    if audio:
        command += ["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000"]
    command += ["-filter_complex", graph]
    for label, path, bitrate in (("[besar]", MAIN_PATH, "1500k"), ("[kecil]", SMALL_PATH, "400k")):
        command += ["-map", label]
        if codec == "h264":
            command += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-bf", "0"]
        else:
            command += ["-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency"]
            command += ["-x265-params", "bframes=0:log-level=error"]
        command += ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate, "-g", str(fps * 2), "-pix_fmt", "yuv420p"]
        if audio:
            command += ["-map", "1:a", "-c:a", "pcm_alaw", "-ar", "8000", "-ac", "1"]
        command += ["-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://127.0.0.1:{port}/{path}"]
    return command


def start_simulator(
    data_dir: Path,
    port: int = SIM_RTSP_PORT,
    codec: str = "h264",
    audio: bool = False,
    read_user: str | None = None,
    read_password: str | None = None,
    mediamtx: str | None = None,
    ffmpeg: str | None = None,
    video: Path | None = None,
) -> tuple[ManagedProcess, ManagedProcess]:
    """Nyalakan kamera tiruan. Mengembalikan (server, penyiar); hentikan penyiar dulu, baru server."""
    if video is not None and not video.is_file():
        raise KitError(f"Berkas video untuk kamera tiruan tidak ditemukan: {video}")
    if port_open(port):
        raise KitError(
            f"Port {port} sedang dipakai program lain. Mungkin kamera tiruan sudah berjalan di jendela lain; "
            "tutup dulu, atau pilih port lain dengan --port."
        )
    command = build_publisher_command(ffmpeg or find_ffmpeg(), port, codec, audio, video=video)
    config = write_config(data_dir, port, read_user, read_password)
    server = ManagedProcess("tiruan-server", [mediamtx or find_mediamtx(data_dir), str(config)], env=clean_environment())
    server.start()
    try:
        ready = wait_port(port, 15.0)
    except BaseException:  # Ctrl+C saat menunggu: server yang sudah menyala tidak boleh tertinggal
        server.stop()
        raise
    if not ready:
        server.stop()
        raise KitError(
            "Kamera tiruan tidak mau menyala. Untuk melihat sebabnya, jalankan ulang dengan catatan rinci: "
            "python -m cctvai --rinci tiruan"
        )
    publisher = ManagedProcess("tiruan-siaran", command, quit_input=b"q\n")
    publisher.start()
    return server, publisher
