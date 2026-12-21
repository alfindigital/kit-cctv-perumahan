from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from cctvai import store as store_module
from cctvai.store import BROKEN, MAX_CLIP_SECONDS, NEW, SENT, SKIPPED, OutboxItem, Store

T0 = datetime(2026, 12, 20, 21, 30, 0)


def open_store(tmp_path, name="data"):
    return Store(tmp_path / name / "cctvai.db")


def test_migrasi_tiga_dari_catatan_tahap_dua_menjaga_isi(tmp_path, monkeypatch):
    path = tmp_path / "data" / "cctvai.db"
    full = store_module.MIGRATIONS
    assert len(full) == 3
    monkeypatch.setattr(store_module, "MIGRATIONS", full[:2])
    old = Store(path)
    clip = old.add_clip("depan", path.parent / "rekaman" / "a.mp4", T0, 60.0, 1000, status=SENT)
    event = old.add_event("depan", "orang", T0, 0.8, path.parent / "kejadian" / "a.jpg")
    old.set_value("rekap", "x")
    old.close()
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 2
    monkeypatch.setattr(store_module, "MIGRATIONS", full)
    new = Store(path)
    assert new.get_clip(clip.id) == clip
    assert new.get_event(event.id) == event
    assert new.get_value("rekap") == "x"
    assert new.outbox_size() == 0
    new.close()
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 3


def test_antrean_kabar_menyimpan_foto_relatif_dan_mengembalikan_jalur_mutlak(tmp_path):
    store = open_store(tmp_path)
    photo = tmp_path / "data" / "kejadian" / "a.jpg"
    item = store.add_outbox("alarm", 42, "ada orang", T0, photo)
    assert isinstance(item, OutboxItem)
    assert (item.kind, item.chat, item.text, item.photo) == ("alarm", 42, "ada orang", photo)
    assert (item.created_at, item.attempts, item.next_at) == (T0, 0, T0)
    plain = store.add_outbox("kabar", 42, "halo", T0)
    assert plain.photo is None
    raw = sqlite3.connect(tmp_path / "data" / "cctvai.db").execute("SELECT photo FROM outbox WHERE id = ?", (item.id,))
    assert raw.fetchone()[0] == "kejadian/a.jpg"
    assert store.due_outbox(T0)[0].photo == photo
    store.close()


def test_kabar_jatuh_tempo_urut_id_dan_dibatasi(tmp_path):
    store = open_store(tmp_path)
    first = store.add_outbox("kabar", 1, "satu", T0)
    second = store.add_outbox("kabar", 1, "dua", T0 - timedelta(hours=1))
    store.add_outbox("kabar", 1, "tiga", T0)
    assert [item.id for item in store.due_outbox(T0)][:2] == [first.id, second.id]
    assert len(store.due_outbox(T0, limit=2)) == 2
    store.delay_outbox(first.id, T0 + timedelta(minutes=5))
    assert first.id not in [item.id for item in store.due_outbox(T0)]
    assert first.id in [item.id for item in store.due_outbox(T0 + timedelta(minutes=5))]
    assert store.outbox_size() == 3
    store.close()


def test_tunda_kabar_dengan_dan_tanpa_hitungan_lalu_buang(tmp_path):
    store = open_store(tmp_path)
    item = store.add_outbox("kabar", 1, "satu", T0)
    store.delay_outbox(item.id, T0 + timedelta(minutes=1))
    store.delay_outbox(item.id, T0 + timedelta(minutes=2), count=False)
    later = store.due_outbox(T0 + timedelta(minutes=2))[0]
    assert (later.attempts, later.next_at) == (1, T0 + timedelta(minutes=2))
    store.drop_outbox(item.id)
    assert store.outbox_size() == 0
    assert store.due_outbox(T0 + timedelta(days=1)) == []
    store.close()


def test_klip_dilewati_ikut_terhapus_karena_umur(tmp_path):
    store = open_store(tmp_path)
    clip = store.add_clip("depan", tmp_path / "data" / "a.mp4", T0, 60.0, 10)
    store.mark_skipped(clip.id, "tanpa kejadian")
    seen = store.get_clip(clip.id)
    assert (seen.status, seen.last_error) == (SKIPPED, "tanpa kejadian")
    assert store.pending_clips() == []
    assert [c.id for c in store.deletable_clips(T0 + timedelta(days=1))] == [clip.id]
    assert store.deletable_clips(T0) == []
    store.mark_deleted(clip.id, T0 + timedelta(days=1))
    assert store.deletable_clips(T0 + timedelta(days=2)) == []
    store.close()


def test_kejadian_bertumpuk_dengan_rentang(tmp_path):
    store = open_store(tmp_path)
    start, end = T0, T0 + timedelta(minutes=1)
    inside = store.add_event("depan", "orang", T0 + timedelta(seconds=10), 0.5)
    store.end_event(inside.id, T0 + timedelta(seconds=20))
    open_one = store.add_event("depan", "mobil", T0 - timedelta(minutes=5), 0.5)
    exact_end = store.add_event("depan", "motor", T0 - timedelta(minutes=2), 0.5)
    store.end_event(exact_end.id, start)
    too_early = store.add_event("depan", "orang", T0 - timedelta(minutes=3), 0.5)
    store.end_event(too_early.id, start - timedelta(seconds=1))
    starts_at_end = store.add_event("depan", "orang", end, 0.5)
    other_cam = store.add_event("kasir", "orang", T0 + timedelta(seconds=5), 0.5)
    ids = [e.id for e in store.events_overlapping("depan", start, end)]
    assert ids == [open_one.id, exact_end.id, inside.id]
    assert starts_at_end.id not in ids and too_early.id not in ids and other_cam.id not in ids
    store.close()


def test_kejadian_dalam_rentang_urut_naik_dan_dibatasi(tmp_path):
    store = open_store(tmp_path)
    a = store.add_event("depan", "orang", T0 + timedelta(minutes=2), 0.5)
    b = store.add_event("kasir", "mobil", T0, 0.5)
    c = store.add_event("kasir", "orang", T0, 0.5)
    store.add_event("depan", "orang", T0 + timedelta(minutes=10), 0.5)
    store.add_event("depan", "orang", T0 - timedelta(seconds=1), 0.5)
    got = store.events_in(T0, T0 + timedelta(minutes=10))
    assert [e.id for e in got] == [b.id, c.id, a.id]
    assert [e.id for e in store.events_in(T0, T0 + timedelta(minutes=10), limit=2)] == [b.id, c.id]
    store.close()


def test_klip_sekitar_hanya_yang_layak(tmp_path):
    store = open_store(tmp_path)
    data = tmp_path / "data"
    start, end = T0, T0 + timedelta(minutes=1)

    def add(name, at, camera="depan", status=NEW):
        return store.add_clip(camera, data / name, at, 60.0, 10, status=status)

    early = add("e.mp4", start - timedelta(seconds=MAX_CLIP_SECONDS))
    late_start = add("l.mp4", end - timedelta(seconds=1))
    too_old = add("o.mp4", start - timedelta(seconds=MAX_CLIP_SECONDS + 1))
    at_end = add("z.mp4", end)
    broken = add("b.mp4", start, status=BROKEN)
    gone = add("g.mp4", start)
    store.mark_deleted(gone.id, T0)
    other = add("k.mp4", start, camera="kasir")
    skipped = add("s.mp4", start + timedelta(seconds=5))
    store.mark_skipped(skipped.id, "x")
    sent = add("t.mp4", start + timedelta(seconds=6), status=SENT)
    ids = [c.id for c in store.clips_around("depan", start, end)]
    assert ids == [early.id, skipped.id, sent.id, late_start.id]
    for bad in (too_old, at_end, broken, gone, other):
        assert bad.id not in ids
    store.close()


def test_hitungan_kejadian_per_kelas(tmp_path):
    store = open_store(tmp_path)
    end = T0 + timedelta(hours=1)
    store.add_event("depan", "orang", T0, 0.5)
    store.add_event("depan", "orang", T0 + timedelta(minutes=1), 0.5)
    store.add_event("kasir", "orang", T0 + timedelta(minutes=2), 0.5)
    store.add_event("depan", "mobil", T0 + timedelta(minutes=3), 0.5)
    store.add_event("depan", "orang", end, 0.5)
    store.add_event("depan", "orang", T0 - timedelta(seconds=1), 0.5)
    assert store.count_events_by_label(T0, end) == {"orang": 3, "mobil": 1}
    assert store.count_events_by_label(T0, end, camera="depan") == {"orang": 2, "mobil": 1}
    assert store.count_events_by_label(end + timedelta(days=1), end + timedelta(days=2)) == {}
    store.close()


def test_foto_di_luar_folder_data_disimpan_apa_adanya(tmp_path):
    store = open_store(tmp_path)
    outside = Path(tmp_path / "lain" / "f.jpg")
    item = store.add_outbox("kabar", 1, "x", T0, outside)
    assert item.photo == outside
    store.close()
