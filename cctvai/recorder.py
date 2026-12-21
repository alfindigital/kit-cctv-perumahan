"""Perekam: FFmpeg memotong siaran dari hub menjadi klip MP4, lalu klip yang sudah selesai dicatat."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Callable

from .config import CameraConfig, RecordConfig
from .errors import KitError
from .hub import HUB_RTSP_PORT, local_url
from .probe import ProbeError, StreamInfo, probe
from .procs import ManagedProcess
from .store import BROKEN, Clip, Store
from .tools import find_ffmpeg

CLIP_TIME_FORMAT = "%Y%m%d-%H%M%S"
LOG = logging.getLogger("cctvai.recorder")


def clips_dir(data_dir: Path, camera_key: str) -> Path:
    return data_dir / "klip" / camera_key


def build_record_command(
    ffmpeg: str, source_url: str, out_dir: Path, clip_seconds: int, audio: bool, info: StreamInfo
) -> list[str]:
    """Perintah FFmpeg: gambar disalin apa adanya, dipotong per clip_seconds, MP4 siap diputar sambil diunduh."""
    if "%" in str(out_dir):
        raise KitError(
            f"Folder data tidak boleh memuat tanda persen (%): {out_dir}. Pindahkan ke folder lain lewat "
            "[umum] folder_data di pengaturan.ini."
        )
    command = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-rtsp_transport", "tcp", "-timeout", "10000000"]
    command += ["-i", source_url, "-map", "0:v:0", "-c:v", "copy"]
    if info.video_codec == "hevc":
        # Tanda hvc1 membuat klip H.265 bisa diputar di perangkat Apple.
        command += ["-tag:v", "hvc1"]
    if audio and info.audio_codec:
        command += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "64k", "-ac", "1"]
    else:
        command += ["-an"]
    command += ["-f", "segment", "-segment_time", str(clip_seconds), "-segment_format", "mp4"]
    command += ["-segment_format_options", "movflags=+faststart", "-reset_timestamps", "1", "-strftime", "1"]
    command.append(str(out_dir / f"{CLIP_TIME_FORMAT}.mp4"))
    return command


def parse_clip_start(path: Path) -> datetime | None:
    try:
        return datetime.strptime(path.stem, CLIP_TIME_FORMAT)
    except ValueError:
        return None


def scan_completed(
    camera_key: str,
    out_dir: Path,
    store: Store,
    include_newest: bool = False,
    probe_fn: Callable[..., StreamInfo] = probe,
) -> list[Clip]:
    """Catat klip yang sudah selesai ditulis. Klip terbaru dianggap masih ditulis, kecuali include_newest."""
    if not out_dir.is_dir():
        return []
    files = sorted(path for path in out_dir.glob("*.mp4") if parse_clip_start(path) is not None)
    if not include_newest:
        files = files[:-1]
    known = store.known_paths(camera_key)
    added: list[Clip] = []
    for path in files:
        if str(path) in known:
            continue
        started = parse_clip_start(path)
        size = path.stat().st_size
        try:
            info = probe_fn(str(path))
        except ProbeError as exc:
            if exc.transient:
                # Gangguan sesaat (komputer sibuk atau berkas sedang dipakai program lain): diperiksa lagi di putaran berikutnya.
                LOG.debug("Klip %s dari kamera %s belum bisa diperiksa: %s", path.name, camera_key, exc)
                continue
            LOG.warning("Klip %s dari kamera %s tidak bisa dibaca dan tidak akan dikirim: %s", path.name, camera_key, exc)
            added.append(store.add_clip(camera_key, path, started, None, size, status=BROKEN, last_error=str(exc)))
            continue
        added.append(store.add_clip(camera_key, path, started, info.duration, size))
    return added


def start_recorder(
    camera: CameraConfig,
    record: RecordConfig,
    data_dir: Path,
    hub_port: int = HUB_RTSP_PORT,
    ffmpeg: str | None = None,
    probe_fn: Callable[..., StreamInfo] = probe,
    on_restart: Callable[[int | None, float], None] | None = None,
) -> ManagedProcess:
    """Nyalakan perekam satu kamera. Bila kamera belum mengirim gambar, perekam mencoba lagi dengan jeda yang makin panjang."""
    out_dir = clips_dir(data_dir, camera.key)
    out_dir.mkdir(parents=True, exist_ok=True)
    executable = ffmpeg or find_ffmpeg()
    source = local_url(camera.key, port=hub_port)

    def command() -> list[str]:
        try:
            info = probe_fn(source, 8.0)
        except ProbeError:
            # Pesan ini muncul di setiap percobaan ulang, jadi dibuat pendek. Petunjuk lengkapnya diberikan supervisor.
            raise KitError(f"{camera.name} belum mengirim gambar") from None
        return build_record_command(executable, source, out_dir, record.clip_seconds, record.audio, info)

    process = ManagedProcess(f"perekam-{camera.key}", command, quit_input=b"q\n", on_restart=on_restart)
    process.start()
    return process
