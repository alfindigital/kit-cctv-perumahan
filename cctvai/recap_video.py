"""Video rekap harian: memotong sorotan dari klip, memberi label, lalu menggabungkannya jadi satu MP4 H.264."""
from __future__ import annotations

import io
import logging
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence

from .config import RecordConfig
from .errors import KitError
from .recap_plan import Highlight, stamp
from .redact import redact
from .store import Store
from .tools import find_ffmpeg

LOG = logging.getLogger("cctvai.recap_video")

OUT_WIDTH = 1280
OUT_HEIGHT = 720
OUT_FPS = 15
KEEP_DAYS = 7
RECAP_FOLDER = "rekap"
MIN_PART_SECONDS = 2.0
FFMPEG_TIMEOUT_SECONDS = 300
LABEL_FONT_SIZE = 28
LABEL_MARGIN = 16
LIBX264_HINT = (
    "FFmpeg di komputer ini tidak punya encoder libx264, jadi video rekap tidak bisa dibuat. "
    "Pasang FFmpeg dari gyan.dev (versi essentials sudah memuat libx264); rekap tetap dikirim sebagai teks."
)


@dataclass(frozen=True)
class Piece:
    """Satu potongan: `seconds` detik dari klip, mulai detik ke-`offset`, dengan label yang ditempel di gambar."""

    clip_path: Path
    offset: float
    seconds: float
    label: str


@dataclass(frozen=True)
class RecapVideo:
    path: Path
    seconds: float
    parts: int


def plan_pieces(store: Store, highlights: Sequence[Highlight], camera_names: Mapping[str, str]) -> list[Piece]:
    """Cocokkan tiap sorotan dengan klip yang memuat waktu mulainya. Yang tidak bisa dipakai dilewati dengan catatan.

    Klip tanpa lama (duration None) dianggap sepanjang durasi klip bawaan RecordConfig.
    """
    default_length = float(RecordConfig().clip_seconds)
    pieces: list[Piece] = []
    for highlight in highlights:
        end = highlight.start + timedelta(seconds=highlight.seconds)
        found = None
        for clip in store.clips_around(highlight.camera, highlight.start, end):
            length = clip.duration if clip.duration is not None else default_length
            offset = (highlight.start - clip.started_at).total_seconds()
            if 0 <= offset < length:
                found = (clip, offset, length)
        if found is None:
            LOG.info("Sorotan di %s pukul %s dilewati: tidak ada klip yang memuatnya.", highlight.camera, stamp(highlight.start))
            continue
        clip, offset, length = found
        if not clip.path.is_file():
            LOG.warning("Klip %s sudah tidak ada di komputer, sorotannya dilewati.", clip.path.name)
            continue
        seconds = min(highlight.seconds, length - offset)
        if seconds < MIN_PART_SECONDS:
            LOG.info("Sorotan di %s pukul %s dilewati: tersisa terlalu pendek di akhir klip.", highlight.camera, stamp(highlight.start))
            continue
        name = camera_names.get(highlight.camera, highlight.camera)
        pieces.append(Piece(clip.path, offset, seconds, f"{name} | {stamp(highlight.start)}"))
    return pieces


def render_label(text: str) -> bytes:
    """Gambar PNG label: teks putih di kotak gelap. Dibuat Pillow supaya tidak bergantung pada fontconfig FFmpeg."""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=LABEL_FONT_SIZE)
    probe_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    left, top, right, bottom = probe_draw.textbbox((0, 0), text, font=font)
    pad = 8
    image = Image.new("RGB", (right - left + 2 * pad, bottom - top + 2 * pad), (20, 20, 20))
    ImageDraw.Draw(image).text((pad - left, pad - top), text, font=font, fill=(255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def build_piece_command(ffmpeg: str, piece: Piece, label_png: Path, out: Path) -> list[str]:
    graph = (
        f"[0:v]scale={OUT_WIDTH}:{OUT_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={OUT_WIDTH}:{OUT_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={OUT_FPS}[v];"
        f"[v][1:v]overlay={LABEL_MARGIN}:{LABEL_MARGIN},format=yuv420p[out]"
    )
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", str(piece.offset), "-t", str(piece.seconds), "-i", str(piece.clip_path),
        "-i", str(label_png),
        "-filter_complex", graph, "-map", "[out]", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p", "-r", str(OUT_FPS),
        "-t", str(piece.seconds), str(out),
    ]


def build_concat_command(ffmpeg: str, list_file: Path, out: Path) -> list[str]:
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", "-movflags", "+faststart", str(out),
    ]


def _run(command: list[str]) -> None:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FFMPEG_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise KitError("FFmpeg terlalu lama menyusun video rekap, jadi dihentikan.") from None
    except OSError as exc:
        raise KitError(f"FFmpeg tidak bisa dijalankan ({redact(str(exc))}).") from None
    if result.returncode == 0:
        return
    text = result.stderr or ""
    if "libx264" in text.lower() and ("unknown encoder" in text.lower() or "not found" in text.lower()):
        raise KitError(LIBX264_HINT)
    lines = text.strip().splitlines()
    detail = redact(lines[-1]) if lines else "tanpa keterangan"
    raise KitError(f"FFmpeg gagal menyusun video rekap ({detail}).")


def _list_line(path: Path) -> str:
    return "file '" + path.as_posix().replace("'", "'\\''") + "'"


def build_recap_video(
    store: Store,
    highlights: Sequence[Highlight],
    camera_names: Mapping[str, str],
    out_dir: Path,
    now: datetime,
    ffmpeg: str | None = None,
) -> RecapVideo | None:
    """Susun video rekap di out_dir. None bila tidak ada potongan yang bisa dipakai; KitError bila FFmpeg gagal."""
    pieces = plan_pieces(store, highlights, camera_names)
    if not pieces:
        return None
    executable = ffmpeg or find_ffmpeg()
    out_dir.mkdir(parents=True, exist_ok=True)
    final = out_dir / f"rekap-{now:%Y%m%d-%H%M%S}.mp4"
    work = out_dir / f"kerja-{now:%Y%m%d-%H%M%S}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        parts: list[Path] = []
        for number, piece in enumerate(pieces, start=1):
            label = work / f"label-{number}.png"
            label.write_bytes(render_label(piece.label))
            part = work / f"bagian-{number}.mp4"
            _run(build_piece_command(executable, piece, label, part))
            parts.append(part)
        list_file = work / "daftar.txt"
        list_file.write_text("\n".join(_list_line(part) for part in parts) + "\n", encoding="utf-8", newline="\n")
        _run(build_concat_command(executable, list_file, final))
    except BaseException:
        final.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return RecapVideo(final, sum(piece.seconds for piece in pieces), len(pieces))


def purge_old(out_dir: Path, now: datetime, keep_days: int = KEEP_DAYS) -> int:
    """Hapus rekap-*.mp4 yang lebih tua dari keep_days hari. Berkas lain tidak disentuh."""
    if not out_dir.is_dir():
        return 0
    limit = (now - timedelta(days=keep_days)).timestamp()
    removed = 0
    for path in out_dir.glob("rekap-*.mp4"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except OSError as exc:
            LOG.warning("Rekap lama %s tidak bisa dihapus (%s).", path.name, redact(str(exc)))
    return removed
