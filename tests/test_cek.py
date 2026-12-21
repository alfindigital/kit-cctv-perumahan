from __future__ import annotations

import pytest

from cctvai import cli
from cctvai.checker import check_camera
from cctvai.commands import cek
from cctvai.config import load_config, parse_rtsp_url
from cctvai.discover import FoundDevice
from cctvai.probe import ProbeError, StreamInfo

IP = "192.168.1.50"
PASSWORD = "p@ss#w&1"
ENCODED = "p%40ss%23w%261"
SECRET_ENV = "CCTVAI_UJI_SANDI"


def fake_check(found: bool = True):
    """Pengganti check_camera: mesin aslinya tetap dipakai, tetapi jaringan dan ffprobe diganti tiruan."""
    calls: list[dict] = []

    def probe_fn(url, timeout_s=10.0):
        if not found:
            raise ProbeError("not_found")
        small = url.endswith("102")
        return StreamInfo("h264", 640 if small else 1920, 360 if small else 1080, 15.0, False, None, None, None)

    def run(ip, user=None, password=None, brand=None, say=lambda text: None):
        calls.append({"ip": ip, "user": user, "password": password, "brand": brand})
        return check_camera(
            ip,
            user,
            password,
            brand=brand,
            probe_fn=probe_fn,
            port_fn=lambda ip, port: port == 8554,
            onvif_fn=lambda ip, user, password, **options: None,
            say=say,
        )

    run.calls = calls
    return run


@pytest.fixture
def no_prompt(monkeypatch):
    def refuse(prompt=""):
        raise AssertionError("kata sandi tidak boleh ditanyakan di tes ini")

    monkeypatch.setattr(cek.getpass, "getpass", refuse)


def test_tanpa_ip_menampilkan_kamera_yang_ditemukan(monkeypatch, capsys):
    devices = [
        FoundDevice("192.168.1.50", ("http://192.168.1.50:8000/onvif/device_service",), "Kam\u00e9ra", "IPC-T1"),
        FoundDevice("192.168.1.77", (), "", ""),
    ]
    monkeypatch.setattr(cek, "discover", lambda timeout=3.0: devices)
    assert cli.main(["cek"]) == 0
    out = capsys.readouterr().out
    assert "Ditemukan 2 kamera" in out and "IPC-T1" in out and "192.168.1.77" in out
    assert "python -m cctvai cek --ip 192.168.1.50" in out
    assert out.isascii()


def test_tanpa_ip_dan_tanpa_kamera_memberi_petunjuk(monkeypatch, capsys):
    monkeypatch.setattr(cek, "discover", lambda timeout=3.0: [])
    assert cli.main(["cek"]) == 1
    assert "python -m cctvai cek --ip ALAMAT-KAMERA" in capsys.readouterr().out


@pytest.mark.parametrize("ip", ["kamera", "192.168.1", "fe80::1", "192.168.1.300"])
def test_ip_tidak_sah_ditolak(ip, capsys, no_prompt):
    assert cli.main(["cek", "--ip", ip, "--tanpa-sandi"]) == 2
    assert "contoh 192.168.1.50" in capsys.readouterr().err


def test_cek_ip_mencetak_laporan_dan_potongan(monkeypatch, capsys):
    run = fake_check()
    monkeypatch.setattr(cek, "check_camera", run)
    monkeypatch.setattr(cek.getpass, "getpass", lambda prompt="": PASSWORD)
    assert cli.main(["cek", "--ip", IP]) == 0
    out = capsys.readouterr().out
    assert run.calls == [{"ip": IP, "user": "admin", "password": PASSWORD, "brand": None}]
    assert "Mencoba alamat siaran" in out
    assert "Laporan cek kamera 192.168.1.50" in out
    assert "rtsp_utama = rtsp://admin:KATASANDI@192.168.1.50:8554/Streaming/Channels/101" in out
    assert "--simpan" in out
    assert PASSWORD not in out and ENCODED not in out
    assert out.isascii()


def test_sandi_dari_variabel_lingkungan(monkeypatch, capsys, no_prompt):
    run = fake_check()
    monkeypatch.setattr(cek, "check_camera", run)
    monkeypatch.setenv(SECRET_ENV, PASSWORD)
    code = cli.main(["cek", "--ip", IP, "--pengguna", "operator", "--sandi-env", SECRET_ENV, "--merek", "bardi"])
    assert code == 0
    assert run.calls == [{"ip": IP, "user": "operator", "password": PASSWORD, "brand": "bardi"}]
    assert PASSWORD not in capsys.readouterr().out


def test_variabel_sandi_yang_kosong_ditolak(monkeypatch, capsys, no_prompt):
    monkeypatch.delenv(SECRET_ENV, raising=False)
    assert cli.main(["cek", "--ip", IP, "--sandi-env", SECRET_ENV]) == 2
    assert SECRET_ENV in capsys.readouterr().err


def test_sandi_kosong_berarti_tanpa_akun(monkeypatch, capsys):
    run = fake_check()
    monkeypatch.setattr(cek, "check_camera", run)
    monkeypatch.setattr(cek.getpass, "getpass", lambda prompt="": "")
    assert cli.main(["cek", "--ip", IP]) == 0
    assert (run.calls[0]["user"], run.calls[0]["password"]) == (None, None)
    assert "rtsp_utama = rtsp://192.168.1.50:8554/Streaming/Channels/101" in capsys.readouterr().out


def test_simpan_menulis_pengaturan(monkeypatch, capsys, tmp_path, no_prompt):
    monkeypatch.setattr(cek, "check_camera", fake_check())
    monkeypatch.setenv(SECRET_ENV, PASSWORD)
    path = tmp_path / "pengaturan.ini"
    code = cli.main(
        ["cek", "--ip", IP, "--sandi-env", SECRET_ENV, "--nama", "toko", "--simpan", "--pengaturan", str(path)]
    )
    out = capsys.readouterr().out
    assert code == 0
    camera = load_config(path, environ={}).cameras[0]
    assert (camera.key, camera.name) == ("toko", "Kamera Toko")
    assert parse_rtsp_url(camera.rtsp_main).password == PASSWORD
    assert "Kata sandi kamera sekarang tertulis di berkas itu" in out
    assert PASSWORD not in out and ENCODED not in out


def test_siaran_tidak_ketemu_kode_1_dan_tidak_menyimpan(monkeypatch, capsys, tmp_path, no_prompt):
    monkeypatch.setattr(cek, "check_camera", fake_check(found=False))
    path = tmp_path / "pengaturan.ini"
    assert cli.main(["cek", "--ip", IP, "--tanpa-sandi", "--simpan", "--pengaturan", str(path)]) == 1
    assert not path.exists()
    assert "Yang sudah dicoba" in capsys.readouterr().out


def test_simpan_tanpa_ip_ditolak(monkeypatch, capsys):
    monkeypatch.setattr(cek, "discover", lambda timeout=3.0: pytest.fail("jaringan tidak boleh disentuh"))
    assert cli.main(["cek", "--simpan"]) == 2
    assert "--ip" in capsys.readouterr().err


def test_nama_kamera_tidak_sah_ditolak(capsys, no_prompt):
    assert cli.main(["cek", "--ip", IP, "--tanpa-sandi", "--nama", "Kamera Depan"]) == 2
    assert "--nama depan" in capsys.readouterr().err
