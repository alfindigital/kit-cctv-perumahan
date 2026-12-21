from __future__ import annotations

import socket
import threading
import time

import pytest

from cctvai.config import CameraConfig
from cctvai.errors import KitError
from cctvai.onvif import OnvifClient, OnvifError
from cctvai.ptz import DIRECTIONS, SPEED, PtzCamera, PtzPool
from fake_onvif import FakeOnvif
from helpers import free_port

PASSWORD = "rahasia"


@pytest.fixture
def camera():
    made = []

    def make(**options) -> FakeOnvif:
        made.append(FakeOnvif(**options))
        return made[-1]

    yield make
    for fake in made:
        fake.close()


@pytest.fixture
def ptz():
    made = []

    def make(url: str, **options) -> PtzCamera:
        config = CameraConfig("depan", "Depan", "rtsp://x/1", onvif_url=url, onvif_user="admin", onvif_password=PASSWORD)
        made.append(PtzCamera(config, **options))
        return made[-1]

    yield make
    for item in made:
        item.close()


def config(key: str, url: str | None) -> CameraConfig:
    return CameraConfig(key, key.title(), "rtsp://x/1", onvif_url=url, onvif_user="admin", onvif_password=PASSWORD)


def wait_until(condition, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def settle(seconds: float = 0.5) -> None:
    """Beri waktu bagi rem yang seharusnya TIDAK menyala. Hanya dipakai untuk membuktikan ketiadaan."""
    time.sleep(seconds)


def test_arah_gerak_baku():
    assert DIRECTIONS == {
        "kiri": (-SPEED, 0.0, 0.0),
        "kanan": (SPEED, 0.0, 0.0),
        "atas": (0.0, SPEED, 0.0),
        "bawah": (0.0, -SPEED, 0.0),
        "perbesar": (0.0, 0.0, SPEED),
        "perkecil": (0.0, 0.0, -SPEED),
    }


@pytest.mark.parametrize("direction", list(DIRECTIONS))
def test_setiap_arah_dikirim_ke_kamera_sebagai_kecepatan_yang_benar(camera, ptz, direction):
    fake = camera()
    ptz(fake.url).move(direction)
    pan, tilt, zoom = DIRECTIONS[direction]
    moves_pan_tilt = bool(pan or tilt)
    assert fake.moves == [
        ("utama", pan if moves_pan_tilt else None, tilt if moves_pan_tilt else None, zoom if zoom else None)
    ]


def test_alamat_tanpa_jalur_dilengkapi_otomatis(camera, ptz):
    fake = camera()
    unit = ptz(f"http://127.0.0.1:{fake.port}")
    assert unit.available() is True


def test_arah_tidak_dikenal_ditolak_dengan_daftar_arah(camera, ptz):
    unit = ptz(camera().url)
    with pytest.raises(KitError) as caught:
        unit.move("miring")
    for name in DIRECTIONS:
        assert name in str(caught.value)


def test_gerak_tanpa_berhenti_dihentikan_rem_otomatis(camera, ptz):
    fake = camera()
    unit = ptz(fake.url, auto_stop=0.2)
    unit.move("kiri")
    assert wait_until(lambda: fake.stops == ["utama"])


def test_gerak_kedua_sebelum_rem_menyalakan_ulang_pewaktu(camera, ptz):
    fake = camera()
    unit = ptz(fake.url, auto_stop=0.6)
    unit.move("kiri")
    time.sleep(0.4)
    unit.move("kanan")
    started = time.monotonic()
    time.sleep(0.4)
    # Pewaktu pertama sudah lewat (0,6 detik sejak gerak pertama), tetapi yang berlaku pewaktu kedua.
    # Bila PC sedang macet dan pemeriksaan ini terlambat, bagian "belum berhenti" dilewati agar tes tidak keliru gagal.
    if time.monotonic() - started < 0.55:
        assert fake.stops == []
    assert wait_until(lambda: len(fake.stops) >= 1)
    settle(0.3)
    assert fake.stops == ["utama"]


def test_gerak_yang_jawabannya_hilang_tetap_dihentikan_rem_otomatis(camera, ptz):
    # Kamera sudah menerima perintah gerak lalu bergerak, tetapi jawabannya tidak sampai ke komputer.
    fake = camera(drop_move_reply=True)
    unit = ptz(fake.url, auto_stop=0.2)
    with pytest.raises(OnvifError):
        unit.move("kiri")
    assert fake.moves != []
    assert wait_until(lambda: fake.stops == ["utama"])


def test_berhenti_membatalkan_rem(camera, ptz):
    fake = camera()
    unit = ptz(fake.url, auto_stop=0.25)
    unit.move("atas")
    unit.stop()
    assert fake.stops == ["utama"]
    settle(0.5)
    assert fake.stops == ["utama"]


def test_kamera_tanpa_ptz_tidak_tersedia_dan_gerak_ditolak(camera, ptz):
    fake = camera(ptz=False)
    unit = ptz(fake.url)
    assert unit.available() is False
    with pytest.raises(KitError) as caught:
        unit.move("kiri")
    assert "PTZ" in str(caught.value)
    assert unit.presets() == []
    unit.stop()
    with pytest.raises(KitError):
        unit.goto("1")
    assert fake.moves == [] and fake.stops == []


def test_kamera_tanpa_ptz_diingat_tanpa_bertanya_lagi(camera, ptz):
    fake = camera(ptz=False)
    unit = ptz(fake.url)
    assert unit.available() is False
    asked = len(fake.calls)
    assert unit.available() is False
    assert len(fake.calls) == asked


class Listener:
    """Port yang menerima sambungan lalu langsung memutusnya, sambil menghitung berapa kali kamera 'ditanya'."""

    def __init__(self) -> None:
        self.count = 0
        self._lock = threading.Lock()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(8)
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            with self._lock:
                self.count += 1
            conn.close()

    def close(self) -> None:
        self._socket.close()


def test_kamera_tidak_menjawab_tidak_ditanya_lagi_sebelum_waktunya(ptz):
    now = [100.0]
    silent = Listener()
    try:
        unit = ptz(f"http://127.0.0.1:{silent.port}", retry_seconds=60.0, clock=lambda: now[0])
        assert unit.available() is False
        asked = silent.count
        assert asked >= 1
        now[0] += 59
        assert unit.available() is False
        with pytest.raises(KitError) as caught:
            unit.move("kiri")
        assert "dihubungi" in str(caught.value)
        assert silent.count == asked
        now[0] += 2
        assert unit.available() is False
        assert silent.count > asked
    finally:
        silent.close()


def test_kamera_mati_total_tidak_terjangkau(ptz):
    # Waktu tunggu pendek lewat pabrik klien: di Windows port tertutup baru ditolak setelah sekitar 2 detik.
    def quick(url, user, password):
        return OnvifClient(url, user, password, timeout=0.3)

    unit = ptz(f"http://127.0.0.1:{free_port()}", client_factory=quick)
    assert unit.available() is False


def test_jam_kamera_melompat_perintah_berikutnya_tetap_berhasil(camera, ptz):
    fake = camera()
    unit = ptz(fake.url)
    unit.move("kiri")
    fake.clock_offset = 3600.0
    unit.move("kanan")
    assert [move[1] for move in fake.moves] == [-SPEED, SPEED]


def test_kata_sandi_salah_membuat_kamera_tidak_tersedia_tanpa_membocorkannya(camera, ptz):
    fake = camera(password="lain")
    unit = ptz(fake.url)
    assert unit.available() is False
    with pytest.raises(KitError) as caught:
        unit.move("kiri")
    assert PASSWORD not in str(caught.value)


def test_penolakan_berulang_dinaikkan_ke_pemanggil_tanpa_kata_sandi(camera, ptz):
    fake = camera()
    unit = ptz(fake.url)
    unit.move("kiri")
    fake.password = "diganti-lagi"
    with pytest.raises(OnvifError) as caught:
        unit.move("kanan")
    assert caught.value.kind == "auth"
    assert PASSWORD not in str(caught.value) and "diganti-lagi" not in str(caught.value)


def test_preset_dan_pindah_preset(camera, ptz):
    fake = camera()
    unit = ptz(fake.url)
    assert [(item.token, item.name) for item in unit.presets()] == [("1", "Pintu masuk"), ("2", "Kasir")]
    unit.goto("2")
    assert fake.gotos == [("utama", "2")]


def test_kumpulan_hanya_membuat_kamera_yang_punya_alamat_onvif(camera):
    fake = camera()
    pool = PtzPool([config("depan", fake.url), config("gudang", None)])
    try:
        assert pool.get("depan") is not None
        assert pool.get("gudang") is None
        assert pool.get("tidak-ada") is None
    finally:
        pool.close()


def test_kumpulan_melaporkan_ketersediaan_tiap_kamera(camera):
    with_ptz = camera()
    without = camera(ptz=False)
    pool = PtzPool([config("depan", with_ptz.url), config("kasir", without.url), config("gudang", None)])
    try:
        assert pool.available() == {"depan": True, "kasir": False, "gudang": False}
    finally:
        pool.close()


def test_kumpulan_meneruskan_pilihan_ke_kamera(camera):
    fake = camera()
    pool = PtzPool([config("depan", fake.url)], auto_stop=0.2)
    try:
        pool.get("depan").move("kiri")
        assert wait_until(lambda: fake.stops == ["utama"])
    finally:
        pool.close()


def test_tutup_saat_kamera_masih_bergerak_langsung_menghentikannya(camera, ptz):
    # Dashboard ditutup di tengah gerak: kamera dihentikan saat itu juga, tidak dibiarkan bergerak sampai mentok.
    fake = camera()
    unit = ptz(fake.url, auto_stop=0.25)
    unit.move("kiri")
    unit.close()
    assert fake.stops == ["utama"]
    settle(0.5)
    assert fake.stops == ["utama"]


def test_tutup_saat_kamera_diam_tidak_mengirim_berhenti(camera, ptz):
    fake = camera()
    unit = ptz(fake.url, auto_stop=0.25)
    unit.move("kiri")
    unit.stop()
    unit.close()
    assert fake.stops == ["utama"]


def test_tutup_tetap_tuntas_walau_kamera_tidak_menjawab_berhenti(camera, ptz):
    fake = camera()
    unit = ptz(fake.url)
    unit.move("kiri")
    fake.close()
    unit.close()
    assert fake.stops == []


def test_tutup_lalu_dipakai_lagi_membuat_klien_baru(camera, ptz):
    fake = camera()
    unit = ptz(fake.url)
    unit.move("kiri")
    unit.close()
    unit.move("kanan")
    assert [move[1] for move in fake.moves] == [-SPEED, SPEED]
