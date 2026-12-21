from __future__ import annotations

import pytest

from cctvai.onvif import OnvifClient, OnvifError, Preset, PtzTarget, device_url
from fake_onvif import FakeOnvif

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
def client():
    made = []

    def make(fake: FakeOnvif, password: str = PASSWORD) -> OnvifClient:
        made.append(OnvifClient(fake.url, "admin", password, timeout=3.0))
        return made[-1]

    yield make
    for item in made:
        item.close()


def test_device_url_menambah_jalur_standar_bila_kosong():
    assert device_url("http://192.168.1.50:8000") == "http://192.168.1.50:8000/onvif/device_service"
    assert device_url("http://192.168.1.50:8000/") == "http://192.168.1.50:8000/onvif/device_service"


def test_device_url_membiarkan_alamat_yang_sudah_punya_jalur():
    assert device_url("http://192.168.1.50:8000/onvif/device_service") == "http://192.168.1.50:8000/onvif/device_service"
    assert device_url("http://cam.lokal/layanan/onvif") == "http://cam.lokal/layanan/onvif"


def test_ptz_target_memakai_alamat_yang_kita_atur_dan_profil_utama(camera, client):
    fake = camera()
    target = client(fake).ptz_target()
    # Kamera tiruan melaporkan IP salah di GetCapabilities; hanya jalurnya yang dipakai.
    assert target == PtzTarget(url=f"http://127.0.0.1:{fake.port}/onvif/ptz_service", profile="utama")


def test_ptz_target_kosong_untuk_kamera_tanpa_ptz(camera, client):
    assert client(camera(ptz=False)).ptz_target() is None


def test_gerak_kiri_kanan_hanya_mengirim_pan_tilt(camera, client):
    fake = camera()
    onvif = client(fake)
    target = onvif.ptz_target()
    onvif.continuous_move(target, 0.5, 0.0, 0.0)
    onvif.continuous_move(target, 0.0, -0.5, 0.0)
    assert fake.moves == [("utama", 0.5, 0.0, None), ("utama", 0.0, -0.5, None)]


def test_gerak_zoom_hanya_mengirim_zoom(camera, client):
    fake = camera()
    onvif = client(fake)
    onvif.continuous_move(onvif.ptz_target(), 0.0, 0.0, -0.5)
    assert fake.moves == [("utama", None, None, -0.5)]


def test_gerak_campuran_mengirim_keduanya(camera, client):
    fake = camera()
    onvif = client(fake)
    onvif.continuous_move(onvif.ptz_target(), -0.5, 0.5, 0.5)
    assert fake.moves == [("utama", -0.5, 0.5, 0.5)]


def test_berhenti_dicatat_kamera(camera, client):
    fake = camera()
    onvif = client(fake)
    onvif.stop(onvif.ptz_target())
    assert fake.stops == ["utama"]


def test_preset_terbaca_lengkap_dengan_nama(camera, client):
    fake = camera()
    onvif = client(fake)
    assert onvif.presets(onvif.ptz_target()) == [Preset("1", "Pintu masuk"), Preset("2", "Kasir")]


def test_pindah_ke_preset(camera, client):
    fake = camera()
    onvif = client(fake)
    onvif.goto_preset(onvif.ptz_target(), "2")
    assert fake.gotos == [("utama", "2")]


def test_preset_tanpa_token_dilewati_dan_nama_kosong_memakai_token(camera, client):
    fake = camera()
    fake.presets = [(None, "Tanpa token"), ("7", None), ("8", "Gudang")]
    onvif = client(fake)
    assert onvif.presets(onvif.ptz_target()) == [Preset("7", "7"), Preset("8", "Gudang")]


def test_token_dengan_karakter_khusus_xml_dikirim_utuh(camera, client):
    fake = camera()
    onvif = client(fake)
    odd = PtzTarget(url=onvif.ptz_target().url, profile="a&b<c>\"d'")
    # Profil tidak dikenal kamera, tetapi isi yang diterima kamera harus utuh dan XML tetap sah.
    with pytest.raises(OnvifError) as caught:
        onvif.stop(odd)
    assert caught.value.kind == "fault"
    assert any("a&amp;b&lt;c&gt;" in body for body in fake.bodies)


def test_token_preset_dengan_tanda_dan_diterima_kamera_apa_adanya(camera, client):
    fake = camera()
    onvif = client(fake)
    with pytest.raises(OnvifError) as caught:
        onvif.goto_preset(onvif.ptz_target(), "x&y<z")
    assert caught.value.kind == "fault"
    # Kamera membaca "x&y<z" apa adanya: pesan galatnya menyebut token preset yang tidak dikenal, bukan XML rusak.
    assert "preset" in str(caught.value).lower()
    assert fake.gotos == []


def test_kata_sandi_salah_memberi_galat_auth(camera, client):
    fake = camera()
    onvif = client(fake, password="keliru99")
    with pytest.raises(OnvifError) as caught:
        onvif.ptz_target()
    assert caught.value.kind == "auth"
    assert "keliru99" not in str(caught.value)


def test_perintah_ptz_ditolak_bila_tanda_tangan_salah(camera, client):
    fake = camera()
    onvif = client(fake)
    target = onvif.ptz_target()
    fake.password = "diganti"
    with pytest.raises(OnvifError) as caught:
        onvif.stop(target)
    assert caught.value.kind == "auth"


def test_laporan_menyatakan_ptz_bila_ada(camera, client):
    assert client(camera()).report().has_ptz is True


def test_laporan_menyatakan_tanpa_ptz_bila_tidak_ada(camera, client):
    assert client(camera(ptz=False)).report().has_ptz is False
