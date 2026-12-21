from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cctvai.detect_loop import CameraStatus
from cctvai.store import Store
from cctvai.upload_policy import GIVE_UP_SECONDS, SETTLE_SECONDS, EventUploadPolicy
from cctvai.uploader import SEND, SKIP, WAIT

T0 = datetime(2026, 12, 18, 9, 0, 0)
CLIP_END = T0 + timedelta(seconds=60)


class Clock:
    def __init__(self, now=CLIP_END):
        self.now = now

    def __call__(self):
        return self.now

    def at(self, seconds_after_end):
        self.now = CLIP_END + timedelta(seconds=seconds_after_end)


def status_at(seconds_after_end, camera="depan"):
    stamp = (CLIP_END + timedelta(seconds=seconds_after_end)).timestamp()
    return {camera: CameraStatus(True, 10, stamp)}


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "cctvai.db")
    yield db
    db.close()


def make(store, tmp_path, status, since=None, clock=None, clip_seconds=60):
    clock = clock or Clock()
    detection = None if status is None else (lambda: status)
    policy = EventUploadPolicy(
        store, clip_seconds, detection, lambda now: since if since is not None else now - timedelta(hours=24), clock
    )
    path = tmp_path / "klip" / "depan" / "20261218-090000.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    clip = store.add_clip("depan", path, T0, 60.0, 1)
    return policy, clip, clock


def add_event(store, camera="depan", start=T0 + timedelta(seconds=10), end=T0 + timedelta(seconds=20)):
    event = store.add_event(camera, "orang", start, 0.9)
    if end is not None:
        store.end_event(event.id, end)
    return event


def test_belum_lewat_20_detik_tunggu(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(5))
    add_event(store)
    clock.at(SETTLE_SECONDS - 1)
    assert policy.choose(clip) == WAIT


def test_deteksi_sudah_lewat_akhir_klip_dan_ada_kejadian_kirim(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3))
    add_event(store)
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SEND


def test_deteksi_sudah_lewat_akhir_klip_tanpa_kejadian_lewati(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3))
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SKIP


def test_kejadian_di_kamera_lain_tidak_dihitung(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3))
    add_event(store, camera="belakang")
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SKIP


def test_deteksi_belum_sampai_dan_belum_120_detik_tunggu(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(-5))
    clock.at(GIVE_UP_SECONDS - 1)
    assert policy.choose(clip) == WAIT


def test_deteksi_belum_pernah_memeriksa_gambar_tunggu(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, {"depan": CameraStatus(True, 0, None)})
    clock.at(60)
    assert policy.choose(clip) == WAIT


def test_sudah_120_detik_kirim_sebagai_cadangan(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(-5))
    clock.at(GIVE_UP_SECONDS)
    assert policy.choose(clip) == SEND


def test_tanpa_status_deteksi_kirim(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, None)
    clock.at(0)
    assert policy.choose(clip) == SEND


def test_kamera_tidak_ada_di_status_kirim(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3, camera="belakang"))
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SEND


def test_sesudah_deteksi_berhenti_klip_tanpa_kejadian_dilewati_tanpa_menunggu(store, tmp_path):
    # Saat jalan ditutup, status deteksi kosong seperti DetectionService sesudah stop dan klip baru saja selesai.
    policy, clip, clock = make(store, tmp_path, {})
    policy.detection_stopped(status_at(-2))
    assert policy.choose(clip) == SKIP


def test_sesudah_deteksi_berhenti_klip_dengan_kejadian_dikirim_tanpa_menunggu(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, {})
    add_event(store)
    policy.detection_stopped(status_at(-2))
    assert policy.choose(clip) == SEND


def test_sesudah_deteksi_berhenti_kamera_tanpa_status_deteksi_tetap_dikirim(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, {})
    policy.detection_stopped(status_at(-2, camera="belakang"))
    assert policy.choose(clip) == SEND


@pytest.mark.parametrize(
    "status",
    [CameraStatus(False, 0, None, "gambar deteksi putus"), status_at(-(SETTLE_SECONDS + 1))["depan"]],
    ids=["belum_pernah_memeriksa", "tertinggal_jauh"],
)
def test_sesudah_deteksi_berhenti_klip_yang_tidak_sempat_diperiksa_tetap_dikirim(store, tmp_path, status):
    # Deteksi yang buta atau jauh tertinggal dari akhir klip tidak boleh membuat klip dilewati (cadangan aman, Ruling 15).
    policy, clip, clock = make(store, tmp_path, {})
    policy.detection_stopped({"depan": status})
    assert policy.choose(clip) == SEND


def test_sesudah_deteksi_berhenti_deteksi_yang_hampir_sampai_akhir_klip_dianggap_sudah_memeriksa(store, tmp_path):
    # Gerakan pada detik-detik terakhir sebelum jalan berhenti tidak sempat diperiksa (Ruling 51).
    policy, clip, clock = make(store, tmp_path, {})
    policy.detection_stopped(status_at(-SETTLE_SECONDS))
    assert policy.choose(clip) == SKIP


def test_kejadian_terbuka_yang_mulai_sebelum_klip_kirim(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3))
    add_event(store, start=T0 - timedelta(minutes=5), end=None)
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SEND


def test_kejadian_selesai_tepat_di_awal_klip_masih_bertumpuk(store, tmp_path):
    policy, clip, clock = make(store, tmp_path, status_at(3))
    add_event(store, start=T0 - timedelta(seconds=30), end=T0)
    clock.at(SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SEND


def test_akhir_klip_memakai_lama_pengaturan_bila_durasi_kosong(store, tmp_path):
    clock = Clock()
    policy, clip, _ = make(store, tmp_path, status_at(3), clock=clock, clip_seconds=30)
    clip = store.add_clip("depan", clip.path.with_name("20261218-090100.mp4"), T0, None, 1)
    # Akhir klip = T0 + 30 detik, jadi deteksi (60 + 3 detik) sudah jauh melewatinya dan 20 detik sudah lewat.
    clock.now = T0 + timedelta(seconds=30 + SETTLE_SECONDS + 1)
    assert policy.choose(clip) == SKIP
    clock.now = T0 + timedelta(seconds=30 + SETTLE_SECONDS - 1)
    assert policy.choose(clip) == WAIT


def test_tahan_bila_ada_kejadian_bertumpuk_sesudah_rekap_terakhir(store, tmp_path):
    policy, clip, _ = make(store, tmp_path, None, since=T0 - timedelta(hours=1))
    add_event(store)
    assert policy.hold(clip) is True


def test_kejadian_sebelum_rekap_terakhir_tidak_menahan(store, tmp_path):
    policy, clip, _ = make(store, tmp_path, None, since=T0 + timedelta(minutes=30))
    add_event(store)
    assert policy.hold(clip) is False


def test_tanpa_kejadian_tidak_menahan(store, tmp_path):
    policy, clip, _ = make(store, tmp_path, None)
    assert policy.hold(clip) is False


def test_kejadian_kamera_lain_tidak_menahan(store, tmp_path):
    policy, clip, _ = make(store, tmp_path, None)
    add_event(store, camera="belakang")
    assert policy.hold(clip) is False


def test_recap_since_menerima_waktu_sekarang_dari_jam(store, tmp_path):
    seen = []
    clock = Clock(T0)
    policy = EventUploadPolicy(store, 60, None, lambda now: seen.append(now) or now - timedelta(hours=1), clock)
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x")
    clip = store.add_clip("depan", path, T0, 60.0, 1)
    policy.hold(clip)
    assert seen == [T0]
