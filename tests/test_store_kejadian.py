from __future__ import annotations

import shutil
import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from cctvai import store as store_module
from cctvai.store import Store

T0 = datetime(2026, 12, 20, 21, 30, 0)


def open_store(tmp_path, name="data"):
    return Store(tmp_path / name / "cctvai.db")


def test_kejadian_dibuka_disentuh_lalu_ditutup(tmp_path):
    store = open_store(tmp_path)
    photo = tmp_path / "data" / "kejadian" / "2026-12-20" / "depan-213000-orang.jpg"
    event = store.add_event("depan", "orang", T0, 0.62, photo)
    assert (event.camera, event.label, event.started_at, event.last_seen_at) == ("depan", "orang", T0, T0)
    assert (event.ended_at, event.score, event.photo) == (None, 0.62, photo)
    store.touch_event(event.id, T0 + timedelta(seconds=3))
    store.touch_event(event.id, T0 + timedelta(seconds=4), score=0.91)
    seen = store.get_event(event.id)
    assert (seen.last_seen_at, seen.score, seen.photo) == (T0 + timedelta(seconds=4), 0.91, photo)
    store.end_event(event.id, T0 + timedelta(seconds=4))
    assert store.get_event(event.id).ended_at == T0 + timedelta(seconds=4)
    assert store.get_event(9999) is None
    store.close()


def test_kejadian_dalam_rentang_waktu_terbaru_dulu(tmp_path):
    store = open_store(tmp_path)
    first = store.add_event("depan", "orang", T0, 0.7)
    second = store.add_event("kasir", "mobil", T0 + timedelta(minutes=5), 0.8)
    store.add_event("depan", "motor", T0 + timedelta(days=1), 0.9)
    day = datetime(2026, 12, 20)
    found = store.events_between(day, day + timedelta(days=1))
    assert [event.id for event in found] == [second.id, first.id]
    assert [event.id for event in store.events_between(day, day + timedelta(days=1), camera="depan")] == [first.id]
    assert [event.id for event in store.events_between(day, day + timedelta(days=1), limit=1)] == [second.id]
    store.close()


def test_kejadian_yang_tertinggal_terbuka_ditutup_pada_waktu_terakhir_terlihat(tmp_path):
    store = open_store(tmp_path)
    left_open = store.add_event("depan", "orang", T0, 0.7)
    store.touch_event(left_open.id, T0 + timedelta(seconds=8))
    done = store.add_event("depan", "mobil", T0, 0.7)
    store.end_event(done.id, T0 + timedelta(seconds=2))
    assert store.end_open_events() == 1
    assert store.get_event(left_open.id).ended_at == T0 + timedelta(seconds=8)
    assert store.get_event(done.id).ended_at == T0 + timedelta(seconds=2)
    assert store.end_open_events() == 0
    store.close()


def test_jalur_foto_ikut_pindah_bersama_folder_data(tmp_path):
    store = open_store(tmp_path, "lama")
    event = store.add_event("depan", "orang", T0, 0.7, tmp_path / "lama" / "kejadian" / "a.jpg")
    store.close()
    shutil.move(str(tmp_path / "lama"), str(tmp_path / "baru"))
    moved = open_store(tmp_path, "baru")
    assert moved.get_event(event.id).photo == tmp_path / "baru" / "kejadian" / "a.jpg"
    moved.close()


def test_pembersihan_hanya_membuang_kejadian_lama_yang_sudah_selesai(tmp_path):
    store = open_store(tmp_path)
    base = tmp_path / "data" / "kejadian"
    old = store.add_event("depan", "orang", T0 - timedelta(days=40), 0.7, base / "lama.jpg")
    store.end_event(old.id, T0 - timedelta(days=40))
    old_without_photo = store.add_event("depan", "mobil", T0 - timedelta(days=40), 0.7)
    store.end_event(old_without_photo.id, T0 - timedelta(days=40))
    old_still_open = store.add_event("depan", "motor", T0 - timedelta(days=40), 0.7, base / "terbuka.jpg")
    fresh = store.add_event("depan", "orang", T0, 0.7, base / "baru.jpg")
    store.end_event(fresh.id, T0)
    assert store.purge_events(T0 - timedelta(days=30)) == [base / "lama.jpg"]
    assert store.get_event(old.id) is None and store.get_event(old_without_photo.id) is None
    assert store.get_event(old_still_open.id) is not None and store.get_event(fresh.id) is not None
    store.close()


def test_catatan_tahap_1_naik_versi_tanpa_kehilangan_klip(tmp_path, monkeypatch):
    path = tmp_path / "data" / "cctvai.db"
    monkeypatch.setattr(store_module, "MIGRATIONS", store_module.MIGRATIONS[:1])
    old = Store(path)
    clip = old.add_clip("depan", tmp_path / "data" / "klip" / "a.mp4", T0, 60.0, 1000)
    old.close()
    monkeypatch.undo()
    new = Store(path)
    assert new.get_clip(clip.id).size_bytes == 1000
    assert new.add_event("depan", "orang", T0, 0.7).id == 1
    new.close()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == len(store_module.MIGRATIONS)
    check.close()


def test_migrasi_yang_gagal_di_tengah_tidak_meninggalkan_sisa(tmp_path, monkeypatch):
    path = tmp_path / "data" / "cctvai.db"
    Store(path).close()
    broken = "CREATE TABLE setengah (x INTEGER); CREATE TABLE clips (y INTEGER);"
    monkeypatch.setattr(store_module, "MIGRATIONS", store_module.MIGRATIONS + [broken])
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    check = sqlite3.connect(path)
    tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "setengah" not in tables
    assert check.execute("PRAGMA user_version").fetchone()[0] == len(store_module.MIGRATIONS) - 1
    check.close()


def test_dua_pembuka_bersamaan_tidak_saling_merusak(tmp_path):
    path = tmp_path / "data" / "cctvai.db"
    path.parent.mkdir(parents=True)
    gate = threading.Barrier(4)
    opened: list[Store] = []
    problems: list[BaseException] = []

    def open_once() -> None:
        try:
            gate.wait(10)
            opened.append(Store(path))
        except BaseException as exc:
            problems.append(exc)

    threads = [threading.Thread(target=open_once) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert problems == []
    assert opened[0].add_event("depan", "orang", T0, 0.7).id == 1
    assert opened[-1].get_event(1).label == "orang"
    for store in opened:
        store.close()
