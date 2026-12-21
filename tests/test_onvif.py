from __future__ import annotations

import base64

import pytest

from cctvai.onvif import OnvifClient, OnvifError, find_onvif, password_digest
from fake_onvif import FakeOnvif
from helpers import free_port

PASSWORD = "rahasia"
WRONG = "keliru99"


@pytest.fixture
def camera():
    made = []

    def make(**options) -> FakeOnvif:
        made.append(FakeOnvif(**options))
        return made[-1]

    yield make
    for fake in made:
        fake.close()


def read_report(url: str, user: str | None = "admin", password: str | None = PASSWORD):
    client = OnvifClient(url, user, password, timeout=3.0)
    try:
        return client.report()
    finally:
        client.close()


def test_tanda_tangan_onvif():
    # Contoh resmi dari ONVIF Application Programmer's Guide, dihitung ulang dengan openssl.
    nonce = base64.b64decode("LKqI6G/AikKCQrN0zqZFlg==")
    assert password_digest(nonce, "2010-09-16T07:50:45Z", "userpassword") == "tuOSpGlFlIXsozq4HFNeeGeFLEI="


@pytest.mark.parametrize("offset", [0.0, 3600.0, -7200.0])
def test_laporan_kamera_walau_jam_kamera_berbeda(camera, offset):
    fake = camera(clock_offset=offset)
    report = read_report(fake.url)
    assert report.url == fake.url
    assert (report.manufacturer, report.model, report.firmware) == ("Tiruan", "T-100", "1.2.3")
    assert abs(report.clock_offset_seconds - offset) < 5
    assert report.has_ptz is True
    assert [(item.token, item.name, item.encoding, item.width, item.height, item.has_ptz) for item in report.profiles] == [
        ("utama", "Utama", "H264", 1280, 720, True),
        ("kecil", "Kecil", "H264", 640, 360, False),
    ]
    assert [item.stream_uri for item in report.profiles] == [
        "rtsp://192.168.1.50:554/utama",
        "rtsp://192.168.1.50:554/kecil",
    ]
    # Layanan media dipanggil di alamat yang kita hubungi, bukan di IP salah yang dilaporkan kamera.
    assert ("/onvif/media_service", "GetProfiles") in fake.calls
    assert all(PASSWORD not in body for body in fake.bodies)


def test_sandi_salah_digolongkan_auth(camera):
    fake = camera()
    with pytest.raises(OnvifError) as caught:
        read_report(fake.url, password=WRONG)
    assert caught.value.kind == "auth"
    assert "kata sandi" in str(caught.value) and WRONG not in str(caught.value)


def test_tanpa_akun_digolongkan_auth(camera):
    fake = camera()
    with pytest.raises(OnvifError) as caught:
        read_report(fake.url, user=None, password=None)
    assert caught.value.kind == "auth"


def test_kamera_yang_meminta_digest_http(camera):
    fake = camera(http_digest=True)
    assert read_report(fake.url).model == "T-100"
    with pytest.raises(OnvifError) as caught:
        read_report(fake.url, password=WRONG)
    assert caught.value.kind == "auth"


def test_kamera_tanpa_ptz(camera):
    report = read_report(camera(ptz=False).url)
    assert report.has_ptz is False
    assert [item.has_ptz for item in report.profiles] == [False, False]


def test_jam_kamera_tertutup_sandi_tetap_dicoba(camera):
    report = read_report(camera(time_needs_auth=True).url)
    assert report.clock_offset_seconds == 0.0 and report.model == "T-100"


def test_alamat_bukan_onvif_digolongkan_unsupported(camera):
    with pytest.raises(OnvifError) as caught:
        read_report(camera(not_onvif=True).url)
    assert caught.value.kind == "unsupported"


def test_alamat_mati_digolongkan_unreachable():
    with pytest.raises(OnvifError) as caught:
        read_report(f"http://127.0.0.1:{free_port()}/onvif/device_service")
    assert caught.value.kind == "unreachable"


def test_mencari_port_onvif(camera):
    fake = camera()
    other = camera(not_onvif=True)
    dead = free_port()
    report = find_onvif("127.0.0.1", "admin", PASSWORD, ports=(dead, other.port, fake.port))
    assert report is not None and report.url == fake.url and report.model == "T-100"
    assert find_onvif("127.0.0.1", "admin", PASSWORD, ports=(dead, other.port)) is None


def test_port_onvif_ketemu_tetapi_sandi_salah(camera):
    fake = camera()
    with pytest.raises(OnvifError) as caught:
        find_onvif("127.0.0.1", "admin", WRONG, ports=(fake.port,))
    assert caught.value.kind == "auth" and caught.value.url == fake.url


def test_jawaban_gb2312_tetap_terbaca(camera):
    # Kamera buatan Tiongkok sering menjawab dengan encoding gb2312, yang ditolak pembaca XML bawaan Python.
    maker = "\u6d77\u5eb7"
    report = read_report(camera(encoding="gb2312", manufacturer=maker).url)
    assert (report.manufacturer, report.model) == (maker, "T-100")
    assert [item.token for item in report.profiles] == ["utama", "kecil"]


def test_jawaban_dengan_encoding_tak_dikenal_digolongkan_unsupported(camera):
    with pytest.raises(OnvifError) as caught:
        read_report(camera(encoding="x-kamera-aneh").url)
    assert caught.value.kind == "unsupported"
