from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cctvai import events
from cctvai.events import BETTER, END, SEEN, START, Change, EventLog, EventTracker
from cctvai.store import Store
from cctvai.vision import Detection

BASE = datetime(2026, 12, 17, 21, 14, 3).timestamp()
ORANG = {"orang": 0.8}


def feed(tracker: EventTracker, steps) -> list[Change]:
    """steps: daftar (detik, skor per kelas). Mengembalikan semua perubahan yang terjadi."""
    changes = []
    for second, scores in steps:
        changes += tracker.update(second, scores)
    return changes


def test_skor_terbaik_per_kelas_yang_dicari():
    found = [
        Detection("orang", 0.6, (0, 0, 10, 10)),
        Detection("orang", 0.9, (0, 0, 10, 10)),
        Detection("hewan", 0.95, (0, 0, 10, 10)),
        Detection("mobil", 0.7, (0, 0, 10, 10)),
    ]
    assert events.best_scores(found, ("orang", "mobil", "motor")) == {"orang": 0.9, "mobil": 0.7}


def test_kejadian_mulai_bila_terlihat_di_dua_dari_tiga_gambar():
    tracker = EventTracker(("orang",))
    assert tracker.update(0.0, ORANG) == []
    assert tracker.update(0.5, {}) == []
    # Waktu mulai adalah saat pertama kali terlihat, bukan saat syaratnya terpenuhi.
    assert tracker.update(1.0, {"orang": 0.9}) == [Change(START, "orang", 0.0, 0.9)]


def test_sekali_terlihat_saja_bukan_kejadian():
    tracker = EventTracker(("orang",))
    steps = [(0.0, ORANG), (0.5, {}), (1.0, {}), (1.5, {}), (2.0, ORANG), (2.5, {}), (3.0, {})]
    assert feed(tracker, steps) == []


def test_kelas_yang_tidak_dicari_diabaikan():
    tracker = EventTracker(("orang",))
    assert feed(tracker, [(0.0, {"hewan": 0.9}), (0.5, {"hewan": 0.9}), (1.0, {"hewan": 0.9})]) == []


def test_selama_berlangsung_skor_lebih_tinggi_dicatat_sebagai_lebih_jelas():
    tracker = EventTracker(("orang",))
    feed(tracker, [(0.0, ORANG), (0.5, ORANG)])
    assert tracker.update(1.0, {"orang": 0.7}) == [Change(SEEN, "orang", 1.0, 0.8)]
    assert tracker.update(1.5, {"orang": 0.95}) == [Change(BETTER, "orang", 1.5, 0.95)]


def test_kejadian_selesai_setelah_sepuluh_detik_tidak_terlihat():
    tracker = EventTracker(("orang",))
    feed(tracker, [(0.0, ORANG), (0.5, ORANG), (1.0, ORANG)])
    quiet = [(1.0 + step * 0.5, {}) for step in range(1, 20)]
    assert feed(tracker, quiet) == []
    # Gambar pada detik 11 berjarak tepat 10 detik dari saat terakhir terlihat (detik 1).
    assert tracker.update(11.0, {}) == [Change(END, "orang", 1.0, 0.8)]
    assert tracker.update(11.5, {}) == []


def test_terlihat_lagi_sebelum_sepuluh_detik_masih_kejadian_yang_sama():
    tracker = EventTracker(("orang",))
    feed(tracker, [(0.0, ORANG), (0.5, ORANG)])
    assert tracker.update(9.0, ORANG) == [Change(SEEN, "orang", 9.0, 0.8)]
    assert tracker.update(18.5, {}) == []
    assert tracker.update(19.0, {}) == [Change(END, "orang", 9.0, 0.8)]


def test_tanpa_gambar_baru_kejadian_tetap_ditutup_lewat_tick():
    tracker = EventTracker(("orang",))
    feed(tracker, [(0.0, ORANG), (0.5, ORANG)])
    assert tracker.tick(10.0) == []
    assert tracker.tick(10.5) == [Change(END, "orang", 0.5, 0.8)]
    assert tracker.tick(11.0) == []


def test_setelah_selesai_kejadian_baru_perlu_dua_gambar_lagi():
    tracker = EventTracker(("orang",))
    feed(tracker, [(0.0, ORANG), (0.5, ORANG), (11.0, {})])
    assert tracker.update(11.5, ORANG) == []
    assert tracker.update(12.0, ORANG) == [Change(START, "orang", 11.5, 0.8)]


def test_gambar_lama_tidak_ikut_dihitung():
    tracker = EventTracker(("orang",))
    # Kamera sempat putus setengah menit: satu gambar sebelum putus tidak boleh digabung dengan satu gambar sesudahnya.
    assert feed(tracker, [(0.0, ORANG), (30.0, ORANG)]) == []
    assert tracker.update(30.5, ORANG) == [Change(START, "orang", 30.0, 0.8)]


def test_tiap_kelas_dilacak_sendiri_sendiri():
    tracker = EventTracker(("orang", "mobil"))
    changes = feed(tracker, [(0.0, {"orang": 0.8}), (0.5, {"orang": 0.8, "mobil": 0.6}), (1.0, {"mobil": 0.7})])
    assert changes == [Change(START, "orang", 0.0, 0.8), Change(START, "mobil", 0.5, 0.7)]


def test_menutup_pelacak_mengakhiri_semua_kejadian_terbuka():
    tracker = EventTracker(("orang", "mobil"))
    feed(tracker, [(0.0, {"orang": 0.8, "mobil": 0.6}), (0.5, {"orang": 0.8, "mobil": 0.6})])
    assert tracker.close() == [Change(END, "orang", 0.5, 0.8), Change(END, "mobil", 0.5, 0.6)]
    assert tracker.close() == []


@pytest.fixture
def log(tmp_path):
    store = Store(tmp_path / "data" / "cctvai.db")
    yield EventLog(store, tmp_path / "data", "depan"), store, tmp_path / "data"
    store.close()


def test_kejadian_baru_dicatat_bersama_fotonya(log):
    event_log, store, data_dir = log
    done = event_log.apply([Change(START, "orang", BASE, 0.8)], b"foto-1")
    photo = data_dir / "kejadian" / "2026-12-17" / "depan-211403-orang.jpg"
    assert [(change.kind, event.photo) for change, event in done] == [(START, photo)]
    assert photo.read_bytes() == b"foto-1"
    saved = store.get_event(done[0][1].id)
    assert (saved.camera, saved.label, saved.score, saved.ended_at) == ("depan", "orang", 0.8, None)
    assert saved.started_at == datetime(2026, 12, 17, 21, 14, 3)


def test_foto_diganti_saat_kejadian_terlihat_lebih_jelas(log):
    event_log, store, data_dir = log
    event = event_log.apply([Change(START, "orang", BASE, 0.8)], b"foto-1")[0][1]
    assert event_log.apply([Change(BETTER, "orang", BASE + 2, 0.95)], b"foto-2") == []
    saved = store.get_event(event.id)
    assert saved.score == 0.95
    assert saved.photo.read_bytes() == b"foto-2"
    assert saved.last_seen_at == datetime(2026, 12, 17, 21, 14, 5)
    assert sorted(item.name for item in saved.photo.parent.iterdir()) == ["depan-211403-orang.jpg"]


def test_masih_terlihat_dicatat_paling_sering_lima_detik_sekali(log):
    event_log, store, _ = log
    event = event_log.apply([Change(START, "orang", BASE, 0.8)], b"foto")[0][1]
    event_log.apply([Change(SEEN, "orang", BASE + 2, 0.8)], b"foto")
    assert store.get_event(event.id).last_seen_at == datetime(2026, 12, 17, 21, 14, 3)
    event_log.apply([Change(SEEN, "orang", BASE + 5, 0.8)], b"foto")
    assert store.get_event(event.id).last_seen_at == datetime(2026, 12, 17, 21, 14, 8)
    assert store.get_event(event.id).photo.read_bytes() == b"foto"


def test_kejadian_selesai_pada_saat_terakhir_terlihat(log):
    event_log, store, _ = log
    event = event_log.apply([Change(START, "orang", BASE, 0.8)], b"foto")[0][1]
    event_log.apply([Change(SEEN, "orang", BASE + 3, 0.8)], b"foto")
    done = event_log.apply([Change(END, "orang", BASE + 3, 0.8)], None)
    assert [(change.kind, item.id) for change, item in done] == [(END, event.id)]
    saved = done[0][1]
    assert saved.ended_at == saved.last_seen_at == datetime(2026, 12, 17, 21, 14, 6)
    # Sesudah selesai, perubahan untuk kelas itu tanpa kejadian terbuka diabaikan.
    assert event_log.apply([Change(END, "orang", BASE + 9, 0.8)], None) == []


def test_tanpa_gambar_kejadian_tetap_dicatat_tanpa_foto(log):
    event_log, store, data_dir = log
    event = event_log.apply([Change(START, "mobil", BASE, 0.7)], None)[0][1]
    assert event.photo is None
    assert not (data_dir / "kejadian").exists()


def test_foto_yang_gagal_disimpan_tidak_menggagalkan_catatan(log):
    event_log, store, data_dir = log
    # Nama "kejadian" sudah dipakai sebuah berkas, jadi folder fotonya tidak bisa dibuat.
    (data_dir / "kejadian").write_text("bukan folder", encoding="utf-8")
    event = event_log.apply([Change(START, "orang", BASE, 0.8)], b"foto")[0][1]
    assert event.photo is None
    assert store.get_event(event.id).label == "orang"


def test_kejadian_lama_dibuang_bersama_fotonya(log):
    event_log, store, data_dir = log
    old = BASE - 31 * 86400
    event_log.apply([Change(START, "orang", old, 0.8)], b"lama")
    event_log.apply([Change(END, "orang", old + 4, 0.8)], None)
    fresh = event_log.apply([Change(START, "orang", BASE, 0.8)], b"baru")[0][1]
    old_day = data_dir / "kejadian" / (datetime.fromtimestamp(old).strftime("%Y-%m-%d"))
    assert old_day.is_dir()
    removed = events.purge(store, datetime.fromtimestamp(BASE) + timedelta(seconds=1))
    assert removed == 1
    assert not old_day.exists()
    assert fresh.photo.is_file()
    day = datetime(2026, 12, 17)
    assert [item.id for item in store.events_between(day - timedelta(days=60), day + timedelta(days=1))] == [fresh.id]
