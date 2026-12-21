from __future__ import annotations

import logging
from datetime import datetime, timedelta

from cctvai.probe import StreamInfo
from cctvai.store import NEW, SENT, SKIPPED, Store
from cctvai.uploader import SEND, SKIP, WAIT, Uploader

T0 = datetime(2026, 12, 18, 9, 0, 0)
GB = 1024**3
INFO = StreamInfo("h264", 1280, 720, 15.0, False, None, 60.0, "avc1")
ARCHIVE, OWNER = -100123, 111


class FakeSender:
    def __init__(self):
        self.videos = []
        self.messages = []

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.videos.append(path.name)

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def make(tmp_path, **options):
    store = Store(tmp_path / "cctvai.db")
    sender = FakeSender()
    clock = Clock()
    options.setdefault("free_bytes", lambda folder: 100 * GB)
    uploader = Uploader(
        store, sender, ARCHIVE, {"depan": "Kamera Depan"}, tmp_path, notify_chat=OWNER, clock=clock,
        probe_fn=lambda target: INFO, **options,
    )
    return store, sender, clock, uploader


def add_clip(store, tmp_path, minute, size=1000, hours_ago=0):
    path = tmp_path / "klip" / "depan" / f"20261218-08{minute:02d}00.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return store.add_clip("depan", path, datetime(2026, 12, 18, 8, minute, 0) - timedelta(hours=hours_ago), 60.0, size)


def test_lewati_menandai_skipped_dan_tidak_mengirim(tmp_path):
    store, sender, clock, uploader = make(tmp_path, choose=lambda clip: SKIP)
    clip = add_clip(store, tmp_path, 1)
    report = uploader.run_once()
    assert report.sent == 0 and sender.videos == []
    saved = store.get_clip(clip.id)
    assert saved.status == SKIPPED and "mode_unggah = kejadian" in saved.last_error
    store.close()


def test_putaran_menghitung_klip_yang_dilewati(tmp_path):
    # Putaran terakhir saat jalan ditutup berulang selama ada klip yang diputuskan, termasuk yang dilewati.
    store, sender, clock, uploader = make(tmp_path, choose=lambda clip: SKIP)
    for minute in (1, 2):
        add_clip(store, tmp_path, minute)
    report = uploader.run_once()
    assert (report.sent, report.skipped) == (0, 2)
    store.close()


def test_klip_dilewati_dihapus_menurut_umur(tmp_path):
    store, sender, clock, uploader = make(tmp_path, choose=lambda clip: SKIP, keep_hours=24)
    clip = add_clip(store, tmp_path, 1)
    uploader.run_once()
    assert clip.path.exists()
    clock.advance(30 * 3600)
    assert uploader.run_once().deleted == 1
    assert not clip.path.exists()
    store.close()


def test_tunggu_tidak_mengirim_klip_yang_lebih_baru(tmp_path):
    first = {}
    store, sender, clock, uploader = make(tmp_path, choose=lambda clip: WAIT if clip.id == first["id"] else SEND)
    older = add_clip(store, tmp_path, 1)
    first["id"] = older.id
    add_clip(store, tmp_path, 2)
    report = uploader.run_once()
    assert report.sent == 0 and sender.videos == []
    assert store.counts() == {NEW: 2}
    store.close()


def test_lewati_lalu_kirim_klip_sesudahnya(tmp_path):
    first = {}
    store, sender, clock, uploader = make(tmp_path, choose=lambda clip: SKIP if clip.id == first["id"] else SEND)
    older = add_clip(store, tmp_path, 1)
    first["id"] = older.id
    add_clip(store, tmp_path, 2)
    assert uploader.run_once().sent == 1
    assert store.counts() == {SKIPPED: 1, SENT: 1}
    assert sender.videos == ["20261218-080200.mp4"]
    store.close()


def test_tanpa_choose_semua_dikirim_seperti_dulu(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    add_clip(store, tmp_path, 1)
    assert uploader.run_once().sent == 1
    store.close()


def test_klip_ditahan_tidak_dihapus_karena_umur(tmp_path):
    held = set()
    store, sender, clock, uploader = make(tmp_path, hold=lambda clip: clip.id in held, keep_hours=24)
    kept = add_clip(store, tmp_path, 1)
    gone = add_clip(store, tmp_path, 2)
    held.add(kept.id)
    uploader.run_once()
    clock.advance(30 * 3600)
    assert uploader.run_once().deleted == 1
    assert kept.path.exists() and not gone.path.exists()
    held.clear()
    assert uploader.run_once().deleted == 1
    assert not kept.path.exists()
    store.close()


def disk_case(tmp_path, held_ids, statuses, floor_gb, free_after):
    """free_after(jumlah klip terhapus) = ruang disk dalam GB."""
    clips = []

    def free(folder):
        return int(free_after(sum(1 for clip in clips if not clip.path.exists())) * GB)

    store, sender, clock, uploader = make(
        tmp_path, min_free_gb=floor_gb, free_bytes=free, hold=lambda clip: clip.id in held_ids
    )
    for minute, status in zip(range(1, len(statuses) + 1), statuses):
        clips.append(add_clip(store, tmp_path, minute))
    for clip, status in zip(clips, statuses):
        if status == "sent":
            store.mark_sent(clip.id, T0)
        else:
            store.mark_skipped(clip.id, "tanpa kejadian")
    return store, sender, clock, uploader, clips


def test_disk_kurang_menghapus_yang_tidak_ditahan_dulu(tmp_path):
    held_ids = set()
    store, sender, clock, uploader, clips = disk_case(
        tmp_path, held_ids, ["sent", "skipped", "sent"], 5.5, lambda gone: 4.0 + gone
    )
    held_ids.add(clips[0].id)
    report = uploader.run_once()
    # Dua klip tak ditahan (skipped dan sent) cukup untuk melewati batas 5,5 GB; yang ditahan tetap ada.
    assert report.deleted == 2
    assert clips[0].path.exists() and not clips[1].path.exists() and not clips[2].path.exists()
    assert uploader.disk_low is False
    store.close()


def test_disk_masih_kurang_menghapus_yang_ditahan_dan_mencatat_peringatan(tmp_path, caplog):
    held_ids = set()
    store, sender, clock, uploader, clips = disk_case(
        tmp_path, held_ids, ["sent", "skipped"], 5.5, lambda gone: 4.0 + gone
    )
    held_ids.update(clip.id for clip in clips)
    with caplog.at_level(logging.WARNING, logger="cctvai.uploader"):
        report = uploader.run_once()
    assert report.deleted == 2
    assert not clips[0].path.exists() and not clips[1].path.exists()
    warnings = [r for r in caplog.records if "sebelum rekap" in r.getMessage()]
    assert len(warnings) == 1
    store.close()


def test_disk_kurang_dan_hanya_ada_klip_skipped_klip_itu_dihapus(tmp_path):
    store, sender, clock, uploader, clips = disk_case(
        tmp_path, set(), ["skipped", "skipped"], 5, lambda gone: 4.0 + 2 * gone
    )
    assert uploader.run_once().deleted == 1
    assert not clips[0].path.exists() and clips[1].path.exists()
    assert uploader.disk_low is False
    store.close()


def test_disk_kurang_klip_skipped_dihapus_pesan_menyebut_dilewati(tmp_path):
    store, sender, clock, uploader, clips = disk_case(
        tmp_path, set(), ["skipped"], 5, lambda gone: 4.0 + 2 * gone
    )
    uploader.run_once()
    assert len(sender.messages) == 1 and "dilewati" in sender.messages[0][1]
    store.close()


def test_notify_fn_dipakai_bila_ada(tmp_path):
    seen = []
    store, sender, clock, uploader = make(tmp_path, notify_fn=lambda text: seen.append(text) or True)
    assert uploader.notify("halo") is True
    assert seen == ["halo"] and sender.messages == []
    store.close()


def test_notify_fn_hasil_dikembalikan(tmp_path):
    store, sender, clock, uploader = make(tmp_path, notify_fn=lambda text: False)
    assert uploader.notify("halo") is False
    store.close()


def test_notify_fn_dipakai_walau_tanpa_chat_pemberitahuan(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    seen = []
    uploader = Uploader(
        store, FakeSender(), ARCHIVE, {}, tmp_path, free_bytes=lambda folder: 100 * GB,
        notify_fn=lambda text: seen.append(text) or True,
    )
    assert uploader.notify("x") is True and seen == ["x"]
    store.close()


def test_store_oldest_deletable_memuat_sent_dan_skipped_terlama_dulu(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    sent = add_clip(store, tmp_path, 3)
    skipped = add_clip(store, tmp_path, 1)
    waiting = add_clip(store, tmp_path, 2)
    broken = add_clip(store, tmp_path, 4)
    removed = add_clip(store, tmp_path, 5)
    store.mark_sent(sent.id, T0)
    store.mark_skipped(skipped.id, "tanpa kejadian")
    store.mark_broken(broken.id, "rusak")
    store.mark_sent(removed.id, T0)
    store.mark_deleted(removed.id, T0)
    assert [clip.id for clip in store.oldest_deletable()] == [skipped.id, sent.id]
    assert [clip.id for clip in store.oldest_deletable(limit=1)] == [skipped.id]
    assert waiting.id not in [clip.id for clip in store.oldest_deletable()]
    store.close()
