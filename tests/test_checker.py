from __future__ import annotations

import dataclasses

import pytest

from cctvai.checker import check_camera, config_snippet, format_report, onvif_setting, open_ports, save_camera
from cctvai.config import load_config, parse_rtsp_url, with_credentials
from cctvai.errors import KitError
from cctvai.onvif import OnvifError, OnvifProfile, OnvifReport
from cctvai.probe import ProbeError, StreamInfo
from cctvai.redact import redact

IP = "192.168.1.50"
PASSWORD = "p@ss#w&1"
ENCODED = "p%40ss%23w%261"
BARDI_MAIN = f"rtsp://{IP}:8554/Streaming/Channels/101"
BARDI_SMALL = f"rtsp://{IP}:8554/Streaming/Channels/102"


def stream(width=1280, height=720, codec="h264", audio=None, b_frames=False) -> StreamInfo:
    return StreamInfo(
        video_codec=codec,
        width=width,
        height=height,
        fps=15.0,
        has_b_frames=b_frames,
        audio_codec=audio,
        duration=None,
        video_tag=None,
    )


class FakeProbe:
    """Pengganti ffprobe: jawabannya ditentukan per alamat (alamat tanpa nama pengguna dan kata sandi)."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, url: str, timeout_s: float = 10.0) -> StreamInfo:
        self.calls.append(url)
        answer = self.answers.get(with_credentials(url, None, None), "not_found")
        if isinstance(answer, str):
            raise ProbeError(answer)
        return answer


def ports(*open_ones: int):
    return lambda ip, port: port in open_ones


def no_onvif(ip, user=None, password=None, **options):
    return None


def onvif_report(*uris: str, ptz: bool = True, offset: float = 0.0) -> OnvifReport:
    profiles = tuple(
        OnvifProfile(
            token=f"p{index}", name=f"Profil {index}", encoding="H264", width=None, height=None, has_ptz=ptz, stream_uri=uri
        )
        for index, uri in enumerate(uris)
    )
    return OnvifReport(
        url=f"http://{IP}:8000/onvif/device_service",
        manufacturer="Tiruan",
        model="T-100",
        firmware="1.2.3",
        clock_offset_seconds=offset,
        has_ptz=ptz,
        profiles=profiles,
    )


def checked(main=None, small=None, report=None, user="admin", password=PASSWORD):
    """Hasil cek dengan pola alamat Bardi, tanpa jaringan sungguhan."""
    answers = {}
    if main is not None:
        answers[BARDI_MAIN] = main
    if small is not None:
        answers[BARDI_SMALL] = small
    return check_camera(
        IP,
        user,
        password,
        probe_fn=FakeProbe(answers),
        port_fn=ports(8000, 8554),
        onvif_fn=lambda ip, user, password, **options: report,
    )


def test_bardi_ketemu_lewat_tebakan_merek():
    probe = FakeProbe({BARDI_MAIN: stream(width=1920, height=1080, audio="pcm_alaw"), BARDI_SMALL: stream(640, 360)})
    result = check_camera(IP, "admin", PASSWORD, probe_fn=probe, port_fn=ports(8554), onvif_fn=no_onvif)
    assert (result.main.url, result.main.source) == (BARDI_MAIN, "Bardi")
    assert result.small.url == BARDI_SMALL
    assert result.onvif is None and result.onvif_problem == "not_found"
    assert result.has_password and not result.auth_failed
    assert probe.calls == [
        f"rtsp://admin:{ENCODED}@{IP}:8554/Streaming/Channels/101",
        f"rtsp://admin:{ENCODED}@{IP}:8554/Streaming/Channels/102",
    ]


def test_port_tertutup_tidak_dicoba():
    probe = FakeProbe({})
    result = check_camera(IP, "admin", PASSWORD, probe_fn=probe, port_fn=ports(), onvif_fn=no_onvif)
    assert result.main is None and probe.calls == []
    assert [(attempt.source, attempt.outcome) for attempt in result.attempts] == [
        ("Bardi", "port_closed"),
        ("V380", "port_closed"),
        ("Tapo", "port_closed"),
    ]
    report = format_report(result)
    assert "Tidak ada port siaran yang terbuka" in report
    assert "RTSP atau ONVIF belum dinyalakan di aplikasi kamera" in report


def test_kamera_tiruan_hanya_dicoba_di_komputer_ini():
    probe = FakeProbe({})
    check_camera("127.0.0.1", probe_fn=probe, port_fn=ports(9554), onvif_fn=no_onvif)
    assert probe.calls == ["rtsp://127.0.0.1:9554/utama"]


def test_berhenti_di_penolakan_pertama():
    probe = FakeProbe({BARDI_MAIN: "auth"})
    result = check_camera(IP, "admin", "sandi-keliru", probe_fn=probe, port_fn=ports(8554, 554), onvif_fn=no_onvif)
    assert result.auth_failed and result.main is None
    assert len(probe.calls) == 1
    report = format_report(result)
    assert "Kamera menolak nama pengguna atau kata sandi" in report
    assert "sandi-keliru" not in report


def test_tanpa_akun_tetapi_kamera_memintanya():
    result = check_camera(IP, probe_fn=FakeProbe({BARDI_MAIN: "auth"}), port_fn=ports(8554), onvif_fn=no_onvif)
    assert result.auth_failed and not result.has_password
    assert "Kamera meminta nama pengguna dan kata sandi" in format_report(result)


def test_alamat_dari_onvif_didahulukan_dan_memakai_ip_yang_ditunjuk():
    report = onvif_report("rtsp://10.0.0.9:554/sub", "rtsp://10.0.0.9:554/main", "rtsp://10.0.0.9:554/main")
    probe = FakeProbe({f"rtsp://{IP}:554/main": stream(1920, 1080), f"rtsp://{IP}:554/sub": stream(640, 360)})
    result = check_camera(
        IP,
        "admin",
        PASSWORD,
        probe_fn=probe,
        port_fn=ports(8000, 554),
        onvif_fn=lambda ip, user, password, **options: report,
    )
    assert (result.main.url, result.main.source) == (f"rtsp://{IP}:554/main", "ONVIF")
    assert result.small.url == f"rtsp://{IP}:554/sub"
    assert len(probe.calls) == 2 and all("10.0.0.9" not in call for call in probe.calls)
    assert all(f"admin:{ENCODED}@" in call for call in probe.calls)


def test_onvif_hanya_dicari_di_port_yang_terbuka():
    seen: dict = {}

    def onvif_fn(ip, user, password, **options):
        seen.update(options, ip=ip, user=user)
        return None

    check_camera(IP, "admin", PASSWORD, probe_fn=FakeProbe({}), port_fn=ports(8899, 554), onvif_fn=onvif_fn)
    assert seen == {"ports": [8899], "ip": IP, "user": "admin"}


def test_onvif_tanpa_siaran_terbaca_lanjut_ke_tebakan():
    report = onvif_report("rtsp://10.0.0.9:554/tidak-ada", "bukan alamat rtsp")
    result = checked(main=stream(), report=report)
    assert result.main.source == "Bardi" and result.small is None
    assert result.onvif is report
    assert [attempt.outcome for attempt in result.attempts][:1] == ["not_found"]


def test_merek_membatasi_tebakan():
    probe = FakeProbe({})
    check_camera(IP, probe_fn=probe, port_fn=ports(554, 8554, 9554), onvif_fn=no_onvif, brand="tapo")
    assert probe.calls == [f"rtsp://{IP}:554/stream1"]
    with pytest.raises(KitError, match="tidak dikenal"):
        check_camera(IP, brand="merek-lain", probe_fn=probe, port_fn=ports(), onvif_fn=no_onvif)


def test_onvif_menolak_akun_dicatat_dan_siaran_tetap_dicari():
    def onvif_fn(ip, user, password, **options):
        raise OnvifError("auth", "ditolak", url=f"http://{IP}:8000/onvif/device_service")

    probe = FakeProbe({BARDI_MAIN: stream()})
    result = check_camera(IP, "admin", PASSWORD, probe_fn=probe, port_fn=ports(8000, 8554), onvif_fn=onvif_fn)
    assert result.onvif is None and result.onvif_problem == "auth"
    assert result.main is not None
    report = format_report(result)
    assert f"ada di http://{IP}:8000, tetapi menolak" in report and "akun ONVIF" in report
    assert "onvif" not in config_snippet(result, "depan", "Kamera Depan")


def test_laporan_dan_potongan_tidak_memuat_kata_sandi():
    result = checked(stream(1920, 1080, audio="pcm_alaw"), stream(640, 360), onvif_report())
    report, snippet = format_report(result), config_snippet(result, "depan", "Kamera Depan")
    for text in (report, snippet, repr(result)):
        assert PASSWORD not in text and ENCODED not in text
    assert report.isascii() and snippet.isascii()
    assert "H.264 1920x1080 15 fps, suara G.711" in report
    assert f"ditemukan di http://{IP}:8000 (Tiruan T-100, firmware 1.2.3)" in report
    assert "[rekam] suara = ya" in report
    assert snippet.splitlines() == [
        "[kamera.depan]",
        "nama = Kamera Depan",
        f"rtsp_utama = rtsp://admin:KATASANDI@{IP}:8554/Streaming/Channels/101",
        f"rtsp_kecil = rtsp://admin:KATASANDI@{IP}:8554/Streaming/Channels/102",
        f"onvif = http://{IP}:8000",
        "onvif_pengguna = admin",
        "onvif_sandi = KATASANDI",
    ]


def test_catatan_h265_bframe_dan_siaran_kecil():
    report = format_report(checked(main=stream(codec="hevc", b_frames=True)))
    assert "Siaran utama memakai H.265" in report
    assert "B-frame" in report
    assert "Siaran kecil tidak ditemukan" in report
    assert "ONVIF tidak ditemukan" in report


def test_catatan_jam_kamera_berbeda_jauh():
    report = format_report(checked(main=stream(), report=onvif_report(offset=-7200.0, ptz=False)))
    assert "Jam kamera berbeda 2 jam dari komputer ini" in report
    assert "tidak didukung kamera ini" in report


def test_nama_dari_kamera_dicetak_aman():
    odd = dataclasses.replace(onvif_report(), manufacturer="Kam\u00e9ra \u6444\u50cf")
    assert format_report(checked(main=stream(), report=odd)).isascii()


def test_potongan_bisa_dibaca_sebagai_pengaturan(tmp_path):
    result = checked(stream(), stream(640, 360), onvif_report())
    path = tmp_path / "pengaturan.ini"
    path.write_text(config_snippet(result, "toko2", "Kamera Toko2") + "\n", encoding="utf-8")
    camera = load_config(path, environ={}).cameras[0]
    assert (camera.key, camera.name) == ("toko2", "Kamera Toko2")
    assert (camera.onvif_url, camera.onvif_user) == (f"http://{IP}:8000", "admin")


def test_simpan_menulis_sandi_dengan_kode_persen(tmp_path):
    path = tmp_path / "pengaturan.ini"
    before = "# catatan saya\n[telegram]\ntoken =\nchat_pemilik = 111\n"
    path.write_text(before, encoding="utf-8")
    result = checked(stream(), stream(640, 360), onvif_report())
    assert save_camera(path, result, "depan", "Kamera Depan", PASSWORD) == path
    text = path.read_text(encoding="utf-8")
    assert text.startswith(before)
    assert f"rtsp_utama = rtsp://admin:{ENCODED}@{IP}:8554/Streaming/Channels/101" in text
    assert f":{PASSWORD}@" not in text
    config = load_config(path, environ={})
    camera = config.cameras[0]
    assert parse_rtsp_url(camera.rtsp_main).password == PASSWORD
    assert parse_rtsp_url(camera.rtsp_small).password == PASSWORD
    assert camera.onvif_password == PASSWORD
    assert config.telegram.chat_owner == 111


def test_simpan_membuat_berkas_dari_contoh(tmp_path):
    path = tmp_path / "baru" / "pengaturan.ini"
    result = checked(main=stream(), user=None, password=None)
    save_camera(path, result, "depan", "Kamera Depan")
    config = load_config(path, environ={})
    assert [camera.key for camera in config.cameras] == ["depan"]
    assert config.cameras[0].rtsp_main == BARDI_MAIN
    assert config.record.clip_seconds == 60
    assert "# [kamera.depan]" in path.read_text(encoding="utf-8")


def test_simpan_menolak_nama_yang_sudah_ada(tmp_path):
    path = tmp_path / "pengaturan.ini"
    path.write_text("[Kamera.Depan]\nrtsp_utama = rtsp://192.168.1.9/x\n", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(KitError, match="--nama"):
        save_camera(path, checked(main=stream()), "depan", "Kamera Depan", PASSWORD)
    assert path.read_bytes() == before


def test_simpan_mengikuti_akhir_baris_berkas(tmp_path):
    path = tmp_path / "pengaturan.ini"
    path.write_bytes(b"[umum]\r\nfolder_data = data")
    save_camera(path, checked(main=stream()), "depan", "Kamera Depan", PASSWORD)
    data = path.read_bytes()
    assert b"folder_data = data\r\n\r\n# Ditambahkan" in data
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert load_config(path, environ={}).cameras[0].key == "depan"


@pytest.mark.parametrize("password", ["sandi ", " sandi", "sandi${HOME}x"])
def test_simpan_menolak_sandi_yang_tidak_bisa_ditulis(tmp_path, password):
    path = tmp_path / "pengaturan.ini"
    result = checked(main=stream(), report=onvif_report(), password=password)
    with pytest.raises(KitError, match="tidak bisa ditulis"):
        save_camera(path, result, "depan", "Kamera Depan", password)
    assert not path.exists()


def test_simpan_tanpa_siaran_atau_nama_salah_ditolak(tmp_path):
    path = tmp_path / "pengaturan.ini"
    with pytest.raises(KitError, match="belum ditemukan"):
        save_camera(path, checked(), "depan", "Kamera Depan")
    with pytest.raises(KitError, match="huruf kecil"):
        save_camera(path, checked(main=stream()), "Kamera Depan", "Kamera Depan")
    assert not path.exists()


def test_port_diperiksa_sekali_per_nomor():
    seen: list[int] = []

    def port_fn(ip, port):
        seen.append(port)
        return port % 2 == 0

    assert open_ports(IP, [554, 8554, 554, 8001], port_fn) == {554, 8554}
    assert sorted(seen) == [554, 8001, 8554]
    assert open_ports(IP, [], port_fn) == set()


def test_alamat_onvif_dipendekkan_bila_jalurnya_baku():
    assert onvif_setting(f"http://{IP}:8000/onvif/device_service") == f"http://{IP}:8000"
    assert onvif_setting(f"http://{IP}/onvif/lain") == f"http://{IP}/onvif/lain"


def test_cek_mendaftarkan_sandi_supaya_tersamar_di_semua_tulisan():
    # Begitu cek dimulai, kata sandi (apa adanya maupun berkode persen) tersamar di catatan dan pesan galat mana pun.
    checked(stream())
    assert redact(f"gagal memakai {PASSWORD} lalu {ENCODED} di alamat") == "gagal memakai *** lalu *** di alamat"
