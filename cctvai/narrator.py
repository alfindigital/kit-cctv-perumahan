"""Narasi AI opsional untuk rekap harian lewat format chat completions. Gagal apa pun = None, rekap memakai kalimat baku."""
from __future__ import annotations

import base64
import io
import logging
import re
import unicodedata
from typing import Sequence

import httpx
from PIL import Image

from .config import AiConfig
from .redact import redact, register_secret

LOG = logging.getLogger("cctvai.narrator")

TIMEOUT_SECONDS = 60.0
PHOTO_LIMIT = 640
MAX_PHOTOS = 4
MAX_CHARS = 1000
MAX_TOKENS = 400
_SUFFIX = "/chat/completions"
SYSTEM_PROMPT = (
    "Kamu menulis narasi rekap harian CCTV sebuah toko untuk pemiliknya, dalam bahasa Indonesia. "
    "Tulis 3 sampai 5 kalimat berdasarkan angka ringkasan dan foto yang diberikan. "
    "Jangan menebak identitas orang. Jangan menyebut ciri wajah. "
    "Jangan mengarang angka yang tidak ada di ringkasan. "
    "Tulis sebagai paragraf biasa, tanpa daftar dan tanpa judul."
)


def endpoint(url: str) -> str:
    """Alamat lengkap permintaan: akhiran /chat/completions ditambahkan bila belum ada."""
    base = url.strip().rstrip("/")
    return base if base.endswith(_SUFFIX) else base + _SUFFIX


def shrink_jpeg(data: bytes, limit: int = PHOTO_LIMIT) -> bytes:
    """Kecilkan foto sampai sisi terpanjangnya paling besar `limit`, hasilnya JPEG."""
    with Image.open(io.BytesIO(data)) as image:
        picture = image.convert("RGB")
    picture.thumbnail((limit, limit))
    out = io.BytesIO()
    picture.save(out, format="JPEG", quality=80)
    return out.getvalue()


def build_payload(ai: AiConfig, summary: str, photos: Sequence[bytes]) -> dict:
    content: list[dict] = [{"type": "text", "text": summary}]
    for number, photo in enumerate(photos[:MAX_PHOTOS], start=1):
        try:
            small = shrink_jpeg(photo)
        except (OSError, ValueError) as exc:
            LOG.warning("Foto ke-%d untuk narasi AI tidak terbaca (%s) dan dilewati.", number, type(exc).__name__)
            continue
        encoded = base64.b64encode(small).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}})
    return {
        "model": ai.model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "max_tokens": MAX_TOKENS,
    }


def _reply_text(body: object) -> str:
    content = body["choices"][0]["message"]["content"]  # type: ignore[index]
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part["text"]
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        ]
        return " ".join(parts)
    raise TypeError("isi jawaban bukan teks")


# Tanda pisah tidak punya padanan ASCII; tanpa pengganti, kata dan rentang jam di kiri-kanannya menyatu.
_DASHES = str.maketrans({"\u2013": "-", "\u2014": " - "})


def _tidy(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text.translate(_DASHES)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_text).strip()


def _clip(text: str, limit: int = MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    ends = [cut.rfind(mark) for mark in ".!?"]
    last = max(ends)
    if last > 0:
        return cut[: last + 1]
    return cut.rsplit(" ", 1)[0].rstrip() if " " in cut else cut


def _fail(reason: str) -> None:
    LOG.warning(redact("Narasi AI gagal (%s). Ringkasan memakai kalimat baku." % reason))
    return None


def narrate(
    ai: AiConfig,
    summary: str,
    photos: Sequence[bytes],
    transport: httpx.BaseTransport | None = None,
    timeout: float = TIMEOUT_SECONDS,
) -> str | None:
    """Minta narasi dari penyedia AI. Hasil ASCII paling banyak MAX_CHARS, atau None bila mati atau gagal."""
    if not ai.enabled:
        return None
    register_secret(ai.api_key)
    headers = {"Content-Type": "application/json"}
    if ai.api_key:
        headers["Authorization"] = "Bearer " + ai.api_key
    try:
        payload = build_payload(ai, summary, photos)
        with httpx.Client(transport=transport, timeout=timeout, trust_env=False) as client:
            response = client.post(endpoint(ai.url), headers=headers, json=payload)
    except httpx.TimeoutException:
        return _fail("waktu habis")
    except httpx.HTTPError as exc:
        return _fail("sambungan gagal: %s" % type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - kontrak: gagal apa pun = None
        return _fail("masukan tidak bisa dikirim: %s" % type(exc).__name__)
    if not response.is_success:
        return _fail("penyedia menjawab status %d" % response.status_code)
    try:
        text = _reply_text(response.json())
    except (ValueError, KeyError, IndexError, TypeError):
        return _fail("jawaban tidak berbentuk yang diharapkan")
    result = _clip(_tidy(text))
    return result or _fail("jawaban kosong")
