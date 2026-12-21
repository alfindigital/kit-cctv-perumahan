from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta

from cctvai.store import BROKEN, HELD, MIGRATIONS, NEW, SENT, Store

T0 = datetime(2026, 12, 17, 8, 0, 0)


def add(store, tmp_path, minute, camera="depan", status=NEW):
    path = tmp_path / camera / f"20261217-08{minute:02d}00.mp4"
    return store.add_clip(camera, path, T0 + timedelta(minutes=minute), 60.0, 1000 + minute, status=status)


def test_klip_baru_tercatat_dan_tidak_dobel(tmp_path):
    store = Store(tmp_path / "data" / "cctvai.db")
    first = add(store, tmp_path, 1)
    again = add(store, tmp_path, 1)
    assert first.id == again.id
    assert first.status == NEW and first.attempts == 0 and first.duration == 60.0
    assert first.started_at == T0 + timedelta(minutes=1)
    assert store.known_paths("depan") == {str(tmp_path / "depan" / "20261217-080100.mp4")}
    assert store.known_paths("belakang") == set()
    store.close()


def test_antrean_berurutan_dari_yang_tertua(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    for minute in (3, 1, 2):
        add(store, tmp_path, minute)
    assert [clip.started_at.minute for clip in store.pending_clips()] == [1, 2, 3]
    assert [clip.started_at.minute for clip in store.pending_clips(limit=2)] == [1, 2]
    store.close()


def test_perubahan_status(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    one, two, three = (add(store, tmp_path, minute) for minute in (1, 2, 3))
    store.mark_sent(one.id, T0 + timedelta(minutes=5))
    store.mark_failed(two.id, "jaringan putus", count=False)
    store.mark_failed(two.id, "ditolak")
    store.mark_broken(three.id, "berkas rusak")
    assert store.get_clip(one.id).status == SENT
    assert store.get_clip(one.id).sent_at == T0 + timedelta(minutes=5)
    failed = store.get_clip(two.id)
    assert (failed.status, failed.attempts, failed.last_error) == (NEW, 1, "ditolak")
    assert store.get_clip(three.id).status == BROKEN
    assert [clip.id for clip in store.pending_clips()] == [two.id]
    assert store.counts() == {NEW: 1, SENT: 1, BROKEN: 1}
    assert store.get_clip(9999) is None
    store.close()


def test_yang_boleh_dihapus_hanya_terkirim_atau_rusak_dan_sudah_tua(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    old_sent, old_new, old_broken, fresh_sent = (add(store, tmp_path, minute) for minute in (1, 2, 3, 50))
    store.mark_sent(old_sent.id, T0)
    store.mark_broken(old_broken.id, "rusak")
    store.mark_sent(fresh_sent.id, T0)
    cutoff = T0 + timedelta(minutes=30)
    assert [clip.id for clip in store.deletable_clips(cutoff)] == [old_sent.id, old_broken.id]
    store.mark_deleted(old_sent.id, T0 + timedelta(hours=1))
    assert [clip.id for clip in store.deletable_clips(cutoff)] == [old_broken.id]
    assert [clip.id for clip in store.oldest_sent()] == [fresh_sent.id]
    assert store.get_clip(old_new.id).status == NEW
    store.close()


def test_klip_ditahan_tidak_antre_dan_tidak_boleh_dihapus(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    held, fresh = (add(store, tmp_path, minute) for minute in (1, 2))
    store.mark_held(held.id, "ditolak Telegram")
    current = store.get_clip(held.id)
    assert (current.status, current.last_error) == (HELD, "ditolak Telegram")
    assert [clip.id for clip in store.pending_clips()] == [fresh.id]
    assert [clip.id for clip in store.held_clips()] == [held.id]
    assert store.deletable_clips(T0 + timedelta(days=30)) == []
    assert store.oldest_sent() == []
    assert store.counts() == {NEW: 1, HELD: 1}
    store.close()


def test_nilai_kunci(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    assert store.get_value("x") is None
    assert store.get_value("x", "0") == "0"
    store.set_value("x", "1")
    store.set_value("x", "2")
    assert store.get_value("x") == "2"
    store.delete_value("x")
    assert store.get_value("x") is None
    store.close()


def test_data_bertahan_setelah_dibuka_ulang(tmp_path):
    path = tmp_path / "cctvai.db"
    store = Store(path)
    clip = add(store, tmp_path, 1)
    store.close()
    reopened = Store(path)
    assert reopened.get_clip(clip.id).path == clip.path
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    reopened.close()


def test_aman_dipakai_dari_beberapa_utas(tmp_path):
    store = Store(tmp_path / "cctvai.db")

    def work(camera):
        for minute in range(30):
            add(store, tmp_path, minute, camera=camera)

    threads = [threading.Thread(target=work, args=(name,)) for name in ("a", "b", "c")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert store.counts() == {NEW: 90}
    store.close()
