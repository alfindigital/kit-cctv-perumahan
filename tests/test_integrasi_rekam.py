"""Tes ujung ke ujung: kamera tiruan, hub, perekam, pengunggah, sampai server Telegram tiruan."""
from __future__ import annotations

import dataclasses
import io
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from cctvai import supervisor
from cctvai.config import Config, load_config
from cctvai.recorder import clips_dir
from cctvai.redact import setup_logging
from cctvai.sender import TelegramSender
from cctvai.store import BROKEN, NEW, SENT
from cctvai.supervisor import run_recording
from fake_telegram import FakeTelegram
from helpers import CameraRig, fake_token

pytestmark = pytest.mark.integrasi

DATA_NAME = "data uji \u00e9"
PASSWORD = "p@ss#w&1"
OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
ARCHIVE = {"id": -1001234567890, "type": "channel", "title": "Arsip CCTV"}
CAPTION = re.compile(r"Kamera Depan \| \d{1,2} \w{3} \d{4} \d\d:\d\d:\d\d")


def capture_log() -> io.StringIO:
    """Pasang catatan seperti program aslinya (tingkat rinci), tetapi ke penampung supaya isinya bisa diperiksa."""
    setup_logging(verbose=True)
    buffer = io.StringIO()
    logging.getLogger().handlers[0].setStream(buffer)
    return buffer


def write_settings(folder: Path, rig: CameraRig, audio: bool = False) -> Config:
    lines = [
        "[umum]",
        f"folder_data = {DATA_NAME}",
        "[telegram]",
        f"token = {fake_token()}",
        f"chat_pemilik = {OWNER['id']}",
        f"chat_arsip = {ARCHIVE['id']}",
        "[kamera.depan]",
        "nama = Kamera Depan",
        f"rtsp_utama = {rig.camera.rtsp_main}",
        f"rtsp_kecil = {rig.camera.rtsp_small}",
        "[rekam]",
        f"suara = {'ya' if audio else 'tidak'}",
    ]
    path = folder / "pengaturan.ini"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    config = load_config(path)
    # Klip 4 detik supaya tes cepat. Lewat pengaturan.ini batas terpendeknya 10 detik.
    return dataclasses.replace(config, record=dataclasses.replace(config.record, clip_seconds=4))


def wait_for(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.25)
    return bool(condition())


@pytest.mark.parametrize("codec, audio", [("h264", False), ("h265", True)])
def test_rekam_sampai_telegram(tools_ready, tmp_path, codec, audio):
    log = capture_log()
    fake = FakeTelegram(fake_token(), [OWNER, ARCHIVE])
    rig = CameraRig(tmp_path / DATA_NAME, codec=codec, audio=audio, password=PASSWORD)
    sender = TelegramSender(fake_token(), base_url=fake.base_url)
    try:
        rig.start_camera()
        config = write_settings(tmp_path, rig, audio)
        counts = run_recording(config, threading.Event(), sender=sender, hub_port=rig.hub_port, duration=18)
    finally:
        sender.close()
        rig.close()
        fake.close()
    videos = fake.sent("sendVideo")
    names = [video["files"]["video"]["filename"] for video in videos]
    assert len(videos) >= 3 and names == sorted(names)
    assert counts == {SENT: len(videos)}
    assert all(video["fields"]["chat_id"] == str(ARCHIVE["id"]) for video in videos)
    assert all(CAPTION.fullmatch(video["fields"]["caption"]) for video in videos)
    assert all(video["files"]["video"]["size"] > 10_000 for video in videos)
    assert all((video["fields"]["width"], video["fields"]["height"]) == ("1280", "720") for video in videos)
    text = log.getvalue()
    assert "Terkirim ke Telegram" in text and "[RTSP source]" in text
    for secret in (PASSWORD, quote(PASSWORD, safe=""), fake_token()):
        assert secret not in text
    hub_settings = (tmp_path / DATA_NAME / "hub" / "mediamtx.yml").read_text(encoding="utf-8")
    assert quote(PASSWORD, safe="") not in hub_settings and "source" not in hub_settings


def test_kamera_putus_lalu_pulih(tools_ready, tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DOWN_AFTER_SECONDS", 8.0)
    monkeypatch.setattr(supervisor, "UP_AFTER_SECONDS", 3.0)
    monkeypatch.setattr(supervisor, "LOOP_SECONDS", 1.0)
    fake = FakeTelegram(fake_token(), [OWNER, ARCHIVE])
    rig = CameraRig(tmp_path / DATA_NAME)
    stop = threading.Event()
    result: dict = {}

    def texts(word: str) -> list[str]:
        return [call["fields"]["text"] for call in fake.sent("sendMessage") if word in call["fields"]["text"]]

    def sent_names() -> list[str]:
        return [call["files"]["video"]["filename"] for call in fake.sent("sendVideo")]

    def work(config: Config) -> None:
        sender = TelegramSender(fake_token(), base_url=fake.base_url)
        try:
            result["counts"] = run_recording(config, stop, sender=sender, hub_port=rig.hub_port)
        except BaseException as exc:
            result["error"] = exc
        finally:
            sender.close()

    thread = None
    try:
        rig.start_camera()
        config = write_settings(tmp_path, rig)
        folder = clips_dir(config.data_dir, "depan")
        thread = threading.Thread(target=work, args=(config,))
        thread.start()
        assert wait_for(lambda: len(sent_names()) >= 1, 40), result
        downs = len(texts("tidak mengirim gambar"))
        rig.stop_camera()
        assert wait_for(lambda: len(texts("tidak mengirim gambar")) > downs, 40), result
        # Klip terakhir sebelum kamera putus ikut terkirim tanpa menunggu kamera pulih.
        assert wait_for(lambda: sent_names() == sorted(path.name for path in folder.glob("*.mp4")), 20), result
        before = len(sent_names())
        ups = len(texts("sudah kembali"))
        rig.start_camera()
        assert wait_for(lambda: len(texts("sudah kembali")) > ups, 90), result
        assert wait_for(lambda: len(sent_names()) > before, 40), result
    finally:
        stop.set()
        if thread is not None:
            thread.join(90)
        rig.close()
        fake.close()
    assert "error" not in result, result
    names = sent_names()
    assert names == sorted(names) and len(names) == len(set(names))
    assert result["counts"].get(NEW, 0) == 0


def test_klip_besar_dibelah_di_jalur_sungguhan(tools_ready, tmp_path):
    limit = 600_000
    fake = FakeTelegram(fake_token(), [OWNER, ARCHIVE])
    rig = CameraRig(tmp_path / DATA_NAME)
    sender = TelegramSender(fake_token(), base_url=fake.base_url)
    try:
        rig.start_camera()
        config = write_settings(tmp_path, rig)
        counts = run_recording(
            config, threading.Event(), sender=sender, hub_port=rig.hub_port, limit_bytes=limit, duration=14
        )
    finally:
        sender.close()
        rig.close()
        fake.close()
    videos = fake.sent("sendVideo")
    assert all(video["files"]["video"]["size"] <= limit for video in videos)
    assert counts.get(NEW, 0) == 0 and counts.get(BROKEN, 0) == 0
    split = [video["fields"]["caption"] for video in videos if " | bagian " in video["fields"]["caption"]]
    assert len(split) >= 2
    # Bagian tiap klip tiba berurutan: 1/N, 2/N, sampai N/N.
    groups: dict[str, list[str]] = {}
    for caption in split:
        stamp, _, part = caption.rpartition(" | bagian ")
        groups.setdefault(stamp, []).append(part)
    for parts in groups.values():
        assert parts == [f"{index}/{len(parts)}" for index in range(1, len(parts) + 1)]
    leftovers = config.data_dir / "bagian"
    assert not leftovers.exists() or not any(leftovers.iterdir())
