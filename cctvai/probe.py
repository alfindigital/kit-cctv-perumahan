"""Membaca jenis siaran (kamera atau berkas) lewat ffprobe, dengan galat yang sudah digolongkan."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass

from .errors import KitError
from .redact import redact
from .tools import find_ffprobe

STREAM_PREFIXES = ("rtsp://", "rtsps://")
# Di Windows, ffprobe yang memeriksa berkas klip diberi grup proses sendiri supaya Ctrl+C di jendela tidak ikut
# mematikannya. Tanpa ini, klip yang sehat bisa tercatat rusak bila Ctrl+C ditekan tepat saat klip itu diperiksa.
# Pemeriksaan siaran (rtsp://) tidak dilindungi: gagalnya hanya berarti "coba lagi", dan program jadi cepat berhenti.
SHIELD_FLAGS = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
MESSAGES = {
    "auth": "Kamera menolak nama pengguna atau kata sandi.",
    "not_found": "Kamera terhubung, tetapi alamat siarannya (bagian setelah nomor port) tidak ada di kamera ini.",
    "unreachable": (
        "Kamera tidak menjawab di alamat dan port itu. Pastikan kamera menyala, satu jaringan dengan komputer ini, "
        "dan RTSP atau ONVIF sudah dinyalakan di aplikasi kameranya."
    ),
    "timeout": "Kamera terlalu lama menjawab.",
    "invalid": "Siaran tidak bisa dibaca.",
}
# Yang dicocokkan adalah kalimatnya, bukan angka "401" atau "404" saja, supaya nomor port seperti 8401 tidak salah terbaca.
AUTH_MARKS = ("unauthorized", "authorization failed", "forbidden", "access denied")
NOT_FOUND_MARKS = ("404 not found", "404 (not found)")
UNREACHABLE_MARKS = (
    "connection to tcp",
    "connection refused",
    "error number -138",
    "timed out",
    "no route to host",
    "network is unreachable",
    "failed to resolve",
)
CODEC_NAMES = {"h264": "H.264", "hevc": "H.265", "pcm_alaw": "G.711", "pcm_mulaw": "G.711", "aac": "AAC"}


class ProbeError(KitError):
    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        message = MESSAGES.get(reason, MESSAGES["invalid"])
        super().__init__(f"{message} ({detail})" if detail and reason == "invalid" else message)

    @property
    def transient(self) -> bool:
        """Gangguan sesaat (komputer sibuk, atau berkas sedang dipakai program lain), bukan bukti bahwa berkasnya rusak."""
        return self.reason == "timeout" or "permission denied" in self.detail.lower()


@dataclass(frozen=True)
class StreamInfo:
    video_codec: str | None
    width: int | None
    height: int | None
    fps: float | None
    has_b_frames: bool
    audio_codec: str | None
    duration: float | None
    video_tag: str | None


def build_probe_command(ffprobe: str, target: str, timeout_s: float) -> list[str]:
    command = [ffprobe, "-v", "error"]
    if target.lower().startswith(STREAM_PREFIXES):
        command += ["-rtsp_transport", "tcp", "-timeout", str(int(timeout_s * 1_000_000))]
    return command + ["-show_streams", "-show_format", "-of", "json", target]


def classify_error(stderr: str) -> str:
    text = stderr.lower()
    if any(mark in text for mark in AUTH_MARKS):
        return "auth"
    if any(mark in text for mark in NOT_FOUND_MARKS):
        return "not_found"
    if any(mark in text for mark in UNREACHABLE_MARKS):
        return "unreachable"
    return "invalid"


def _fraction(value: str | None) -> float | None:
    if not value:
        return None
    top, _, bottom = value.partition("/")
    try:
        number, divisor = float(top), float(bottom or 1)
    except ValueError:
        return None
    return number / divisor if divisor else None


def parse_probe_output(text: str) -> StreamInfo:
    data = json.loads(text)
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None:
        raise ProbeError("invalid", "tidak ada gambar di siaran ini")
    duration = data.get("format", {}).get("duration")
    try:
        seconds = float(duration) if duration is not None else None
    except ValueError:
        seconds = None
    return StreamInfo(
        video_codec=video.get("codec_name"),
        width=video.get("width"),
        height=video.get("height"),
        fps=_fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")),
        has_b_frames=bool(video.get("has_b_frames", 0)),
        audio_codec=audio.get("codec_name") if audio else None,
        duration=seconds,
        video_tag=video.get("codec_tag_string"),
    )


def probe(target: str, timeout_s: float = 10.0, ffprobe: str | None = None, run=subprocess.run) -> StreamInfo:
    """Baca jenis siaran. Menaikkan ProbeError dengan alasan yang sudah digolongkan."""
    command = build_probe_command(ffprobe or find_ffprobe(), target, timeout_s)
    flags = 0 if target.lower().startswith(STREAM_PREFIXES) else SHIELD_FLAGS
    try:
        result = run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s + 5,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        raise ProbeError("timeout") from None
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise ProbeError(classify_error(result.stderr), redact(lines[-1]) if lines else "")
    try:
        return parse_probe_output(result.stdout)
    except ValueError:
        raise ProbeError("invalid", "jawaban ffprobe tidak terbaca") from None


def describe(info: StreamInfo) -> str:
    """Ringkasan satu baris untuk manusia, contoh: H.264 1280x720 15 fps, suara G.711."""
    video = CODEC_NAMES.get(info.video_codec or "", info.video_codec or "?")
    text = f"{video} {info.width}x{info.height}"
    if info.fps:
        text += f" {info.fps:g} fps"
    if info.audio_codec:
        return text + f", suara {CODEC_NAMES.get(info.audio_codec, info.audio_codec)}"
    return text + ", tanpa suara"
