from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import datetime, timedelta

import numpy as np
import pytest

from cctvai import detect_loop
from cctvai.config import CameraConfig, DetectConfig
from cctvai.detect_loop import DetectionService, describe
from cctvai.errors import KitError
from cctvai.events import END, START, Change
from cctvai.frames import Frame
from cctvai.store import Store
from cctvai.vision import Detection
from helpers import kit_config

BASE = datetime(2026, 12, 17, 21, 14, 3).timestamp()
DAY = datetime(2026, 12, 17)
PERSON = Detection("orang", 0.9, (10.0, 5.0, 30.0, 30.0))
CAR_RIGHT = Detection("mobil", 0.8, (40.0, 5.0, 60.0, 30.0))
ANIMAL = Detection("hewan", 0.9, (10.0, 5.0, 30.0, 30.0))
MAIN = "rtsp://192.168.1.50:8554/utama"


class ListReader:
    def __init__(self, frames=()) -> None:
        self.frames = list(frames)
        self.online = True
        self.started = self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True
        self.online = False

    def take(self):
        return self.frames.pop(0) if self.frames else None


class MarkDetector:
    """Detektor tiruan: nilai piksel pertama gambar menentukan apa yang terlihat."""

    def __init__(self, table) -> None:
        self.table = table

    def detect(self, image):
        answer = self.table.get(int(image[0, 0, 0]), [])
        if isinstance(answer, Exception):
            raise answer
        return list(answer)


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def frame(mark: int, second: float) -> Frame:
    return Frame(np.full((36, 64, 3), mark, dtype=np.uint8), BASE + second)


class Rig:
    def __init__(self, tmp_path, readers, table, cameras=None, detect=None) -> None:
        self.now = BASE
        self.seen = []
        self.urls = {}
        self.config = kit_config(tmp_path / "data", cameras=cameras, detect=detect)
        self.store = Store(self.config.data_dir / "cctvai.db")

        def reader_for(camera, url, fps):
            self.urls[camera.key] = (url, fps)
            return readers[camera.key]

        self.service = DetectionService(
            self.config,
            self.store,
            hub_port=18554,
            detector=MarkDetector(table),
            reader_factory=reader_for,
            on_event=lambda camera, change, event: self.seen.append((camera.key, change.kind, event.label)),
            clock=lambda: self.now,
        )

    def events(self):
        return self.store.events_between(DAY - timedelta(days=40), DAY + timedelta(days=2))


@pytest.fixture
def rig_factory(tmp_path):
    rigs = []

    def make(readers, table, **options) -> Rig:
        rigs.append(Rig(tmp_path, readers, table, **options))
        return rigs[-1]

    yield make
    for rig in rigs:
        rig.service.stop()
        rig.store.close()


def test_kejadian_dicatat_dari_dua_gambar_berurutan(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5)])
    rig = rig_factory({"depan": reader}, {1: [PERSON]})
    rig.service.start(threaded=False)
    assert reader.started
    assert rig.service.process_once() == 1
    assert rig.events() == []
    assert rig.service.process_once() == 1
    saved = rig.events()
    assert [(item.camera, item.label, item.score, item.ended_at) for item in saved] == [("depan", "orang", 0.9, None)]
    assert saved[0].started_at == datetime(2026, 12, 17, 21, 14, 3)
    assert saved[0].photo.read_bytes()[:2] == b"\xff\xd8"
    assert rig.seen == [("depan", START, "orang")]
    assert rig.service.process_once() == 0


def test_alamat_gambar_memakai_siaran_kecil_bila_ada(rig_factory):
    cameras = (
        CameraConfig(key="depan", name="Kamera Depan", rtsp_main=MAIN, rtsp_small=MAIN + "-kecil"),
        CameraConfig(key="kasir", name="Kamera Kasir", rtsp_main=MAIN),
    )
    rig = rig_factory({"depan": ListReader(), "kasir": ListReader()}, {}, cameras=cameras, detect=DetectConfig(fps=4.0))
    rig.service.start(threaded=False)
    assert rig.urls == {
        "depan": ("rtsp://127.0.0.1:18554/depan-kecil", 4.0),
        "kasir": ("rtsp://127.0.0.1:18554/kasir", 4.0),
    }


def test_deteksi_di_luar_zona_diabaikan(rig_factory):
    camera = CameraConfig(key="depan", name="Kamera Depan", rtsp_main=MAIN, zone=(0.0, 0.0, 50.0, 100.0))
    reader = ListReader([frame(1, 0.0), frame(1, 0.5), frame(1, 1.0)])
    # Titik tengah mobil ada di 78 persen lebar gambar, di luar zona kiri.
    rig = rig_factory({"depan": reader}, {1: [CAR_RIGHT]}, cameras=(camera,))
    rig.service.start(threaded=False)
    for _ in range(3):
        rig.service.process_once()
    assert rig.events() == [] and rig.seen == []


def test_hewan_ditandai_di_gambar_tetapi_bukan_kejadian(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5), frame(2, 1.0)])
    rig = rig_factory({"depan": reader}, {1: [ANIMAL], 2: []})
    rig.service.start(threaded=False)
    rig.service.process_once()
    with_box, _ = rig.service.latest_image("depan")
    rig.service.process_once()
    rig.service.process_once()
    plain, at = rig.service.latest_image("depan")
    assert rig.events() == []
    assert at == BASE + 1.0
    # Gambar polos tanpa kotak lebih kecil daripada gambar yang digambari kotak dan label.
    assert plain[:2] == b"\xff\xd8" and len(with_box) > len(plain)


def test_kelas_yang_tidak_dipilih_di_pengaturan_bukan_kejadian(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5), frame(1, 1.0)])
    rig = rig_factory({"depan": reader}, {1: [CAR_RIGHT]}, detect=DetectConfig(classes=("orang",)))
    rig.service.start(threaded=False)
    for _ in range(3):
        rig.service.process_once()
    assert rig.events() == []


def test_gambar_bertanda_belum_ada_sebelum_gambar_pertama(rig_factory):
    rig = rig_factory({"depan": ListReader()}, {})
    rig.service.start(threaded=False)
    assert rig.service.latest_image("depan") is None
    assert rig.service.latest_image("tidakada") is None


def test_tanpa_gambar_baru_kejadian_ditutup_setelah_sepuluh_detik(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5)])
    rig = rig_factory({"depan": reader}, {1: [PERSON]})
    rig.service.start(threaded=False)
    rig.service.process_once()
    rig.service.process_once()
    rig.now = BASE + 9.0
    rig.service.process_once()
    assert rig.events()[0].ended_at is None
    rig.now = BASE + 10.5
    rig.service.process_once()
    assert rig.events()[0].ended_at == datetime(2026, 12, 17, 21, 14, 3)
    assert rig.seen == [("depan", START, "orang"), ("depan", END, "orang")]


def test_berhenti_menutup_kejadian_yang_masih_berlangsung(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5), frame(1, 4.0)])
    rig = rig_factory({"depan": reader}, {1: [PERSON]})
    rig.service.start(threaded=False)
    for _ in range(3):
        rig.service.process_once()
    rig.service.stop()
    assert reader.stopped
    saved = rig.events()[0]
    assert saved.ended_at == saved.last_seen_at == datetime(2026, 12, 17, 21, 14, 7)
    assert rig.seen[-1] == ("depan", END, "orang")


def test_galat_di_satu_kamera_tidak_menghentikan_kamera_lain(rig_factory, caplog):
    cameras = (
        CameraConfig(key="depan", name="Kamera Depan", rtsp_main=MAIN),
        CameraConfig(key="kasir", name="Kamera Kasir", rtsp_main=MAIN),
    )
    readers = {
        "depan": ListReader([frame(9, 0.0), frame(9, 0.5), frame(9, 1.0)]),
        "kasir": ListReader([frame(1, 0.0), frame(1, 0.5), frame(1, 1.0)]),
    }
    rig = rig_factory(readers, {9: KitError("Model deteksi gagal dijalankan: uji"), 1: [PERSON]}, cameras=cameras)
    rig.service.start(threaded=False)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            rig.service.process_once()
    assert [(item.camera, item.label) for item in rig.events()] == [("kasir", "orang")]
    # Galat yang sama tidak dicatat berulang-ulang.
    assert len([record for record in caplog.records if "gagal dijalankan" in record.getMessage()]) == 1


def test_kejadian_yang_tertinggal_terbuka_ditutup_saat_mulai(rig_factory):
    rig = rig_factory({"depan": ListReader()}, {})
    stale = rig.store.add_event("depan", "orang", datetime(2026, 12, 17, 8, 0, 0), 0.7)
    rig.service.start(threaded=False)
    assert rig.store.get_event(stale.id).ended_at == datetime(2026, 12, 17, 8, 0, 0)


def test_keadaan_tiap_kamera(rig_factory):
    reader = ListReader([frame(1, 0.0)])
    rig = rig_factory({"depan": reader}, {1: []})
    rig.service.start(threaded=False)
    before = rig.service.status()["depan"]
    assert (before.online, before.frames, before.last_frame_at) == (True, 0, None)
    rig.service.process_once()
    after = rig.service.status()["depan"]
    assert (after.frames, after.last_frame_at) == (1, BASE)
    reader.online = False
    assert rig.service.status()["depan"].online is False


def test_masalah_deteksi_terlihat_di_keadaan_lalu_hilang_setelah_pulih(rig_factory):
    reader = ListReader([frame(9, 0.0), frame(1, 0.5)])
    rig = rig_factory({"depan": reader}, {9: KitError("Model deteksi gagal dijalankan: uji"), 1: []})
    rig.service.start(threaded=False)
    assert rig.service.status()["depan"].problem is None
    rig.service.process_once()
    assert "gagal dijalankan" in rig.service.status()["depan"].problem
    rig.service.process_once()
    assert rig.service.status()["depan"].problem is None


def test_galat_tak_terduga_dicatat_sekali_beserta_jejaknya(rig_factory, caplog):
    reader = ListReader([frame(8, 0.0), frame(8, 0.5), frame(1, 1.0), frame(8, 1.5)])
    rig = rig_factory({"depan": reader}, {8: RuntimeError("bentuk tensor salah"), 1: []})
    rig.service.start(threaded=False)
    with caplog.at_level(logging.WARNING):
        for _ in range(4):
            rig.service.process_once()
    records = [record for record in caplog.records if "galat tak terduga" in record.getMessage()]
    # Sekali untuk dua kegagalan pertama, sekali lagi setelah sempat pulih.
    assert len(records) == 2
    assert all(record.exc_info for record in records)
    assert "bentuk tensor salah" in rig.service.status()["depan"].problem


def test_kejadian_dan_foto_lebih_dari_30_hari_dibuang_oleh_utas_kerja(rig_factory):
    rig = rig_factory({"depan": ListReader()}, {})
    photo = rig.config.data_dir / "kejadian" / "2026-11-10" / "depan-080000-orang.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"\xff\xd8foto")
    old = rig.store.add_event("depan", "orang", datetime(2026, 11, 10, 8, 0, 0), 0.7, photo=photo)
    rig.store.end_event(old.id, datetime(2026, 11, 10, 8, 0, 20))
    recent = rig.store.add_event("depan", "mobil", datetime(2026, 12, 1, 8, 0, 0), 0.7)
    rig.store.end_event(recent.id, datetime(2026, 12, 1, 8, 0, 20))
    rig.service.start()
    try:
        assert wait_until(lambda: not photo.exists())
    finally:
        rig.service.stop()
    assert rig.store.get_event(old.id) is None
    assert rig.store.get_event(recent.id) is not None
    assert not photo.parent.exists()


def test_perintah_kedua_yang_ditolak_tidak_menutup_kejadian_yang_berjalan(tmp_path, monkeypatch):
    # Hub dinyalakan sebelum kejadian lama ditutup: perintah kedua yang ditolak karena port terpakai
    # tidak boleh menutup kejadian milik perintah pertama yang masih berjalan.
    config = kit_config(tmp_path / "data")
    store = Store(config.data_dir / "cctvai.db")
    running = store.add_event("depan", "orang", datetime(2026, 12, 17, 8, 0, 0), 0.7)
    store.close()

    def busy_hub(*args, **kwargs):
        raise KitError("Port 8554 di komputer ini sedang dipakai program lain.")

    monkeypatch.setattr(detect_loop, "load_detector", lambda detect, data_dir: MarkDetector({}))
    monkeypatch.setattr(detect_loop, "start_hub", busy_hub)
    with pytest.raises(KitError):
        detect_loop.run_detection(config, threading.Event(), duration=0.1)
    store = Store(config.data_dir / "cctvai.db")
    try:
        assert store.get_event(running.id).ended_at is None
    finally:
        store.close()


@pytest.mark.parametrize("trouble", ["ctrl_c_kedua", "galat"])
def test_penutupan_deteksi_tetap_mematikan_hub(tmp_path, monkeypatch, trouble):
    # Ctrl+C yang ditekan lagi saat deteksi sedang menutup, atau galat di satu langkah penutupan, tidak boleh
    # melewatkan hub: MediaMTX yang tertinggal memegang port membuat perintah berikutnya ditolak.
    closed = []

    class Hub:
        def stop(self):
            closed.append("hub")

    class TroubledService:
        def __init__(self, *args, **kwargs):
            pass

        def load(self):
            pass

        def start(self):
            pass

        def stop(self):
            closed.append("deteksi")
            if trouble == "galat":
                raise RuntimeError("basis data terkunci")
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(detect_loop, "DetectionService", TroubledService)
    monkeypatch.setattr(detect_loop, "start_hub", lambda *args, **kwargs: Hub())
    try:
        detect_loop.run_detection(kit_config(tmp_path / "data"), threading.Event(), duration=0.1)
    except (KeyboardInterrupt, RuntimeError):
        pass  # kode lama: penutupan terpotong di tengah jalan
    assert closed == ["deteksi", "hub"]


def test_model_yang_belum_terpasang_menggagalkan_mulai(tmp_path):
    config = kit_config(tmp_path / "data")
    store = Store(config.data_dir / "cctvai.db")
    try:
        service = DetectionService(config, store, reader_factory=lambda camera, url, fps: ListReader())
        with pytest.raises(KitError) as caught:
            service.start(threaded=False)
        assert "python -m cctvai pasang" in str(caught.value)
    finally:
        store.close()


def test_utas_kerja_memproses_gambar_lalu_berhenti_rapi(rig_factory):
    reader = ListReader([frame(1, 0.0), frame(1, 0.5)])
    rig = rig_factory({"depan": reader}, {1: [PERSON]})
    rig.service.start()
    try:
        assert wait_until(lambda: len(rig.events()) == 1)
    finally:
        rig.service.stop()
    assert reader.stopped


def test_keterangan_kejadian_untuk_layar(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    try:
        event = store.add_event("depan", "orang", datetime(2026, 12, 17, 21, 14, 3), 0.87)
        started = describe("Kamera Depan", Change(START, "orang", BASE, 0.87), event)
        assert started == "Kejadian mulai: orang di Kamera Depan pukul 21:14:03 (skor 87%)"
        store.touch_event(event.id, datetime(2026, 12, 17, 21, 14, 25))
        store.end_event(event.id, datetime(2026, 12, 17, 21, 14, 25))
        ended = describe("Kamera Depan", Change(END, "orang", BASE + 22, 0.87), store.get_event(event.id))
        assert ended == "Kejadian selesai: orang di Kamera Depan, 21:14:03 sampai 21:14:25 (22 detik)"
        assert started.isascii() and ended.isascii()
    finally:
        store.close()
