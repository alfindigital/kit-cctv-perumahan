from __future__ import annotations

import socket

import pytest

from cctvai import hub
from cctvai.config import HUB_PORTS, CameraConfig
from cctvai.errors import KitError
from cctvai.probe import ProbeError, StreamInfo
from helpers import free_port, free_udp_port

MAIN = "rtsp://admin:rahasia@192.168.1.50:8554/Streaming/Channels/101"
SMALL = "rtsp://admin:rahasia@192.168.1.50:8554/Streaming/Channels/102"
INFO = StreamInfo("h264", 1280, 720, 15.0, False, None, None, "avc1")


def camera(key, small=None):
    return CameraConfig(key=key, name=key.capitalize(), rtsp_main=MAIN, rtsp_small=small)


def test_nama_jalur_dan_alamat_lokal():
    assert hub.path_name("depan") == "depan"
    assert hub.path_name("depan", small=True) == "depan-kecil"
    assert hub.local_url("depan") == "rtsp://127.0.0.1:6665/depan"
    assert hub.local_url("kasir2", small=True, port=18554) == "rtsp://127.0.0.1:18554/kasir2-kecil"


def test_siaran_untuk_deteksi_kecil_bila_ada_kalau_tidak_utama():
    assert hub.small_or_main_url(camera("depan", SMALL), 18554) == "rtsp://127.0.0.1:18554/depan-kecil"
    assert hub.small_or_main_url(camera("kasir2")) == "rtsp://127.0.0.1:6665/kasir2"


def test_alamat_kamera_dikirim_lewat_variabel_lingkungan():
    env = hub.source_environment([camera("depan", SMALL), camera("kasir2")])
    assert env == {
        "MTX_PATHS_DEPAN_SOURCE": MAIN,
        "MTX_PATHS_DEPAN-KECIL_SOURCE": SMALL,
        "MTX_PATHS_KASIR2_SOURCE": MAIN,
    }


def test_nama_kamera_bermakna_khusus_ditolak():
    with pytest.raises(KitError) as caught:
        hub.source_environment([camera("all")])
    assert "[kamera.all]" in str(caught.value)


def test_berkas_pengaturan_hub_tidak_memuat_alamat_kamera(tmp_path):
    path = hub.write_config(tmp_path / "data", 18554)
    text = path.read_text(encoding="utf-8")
    assert path == tmp_path / "data" / "hub" / "mediamtx.yml"
    assert "rtspAddress: 127.0.0.1:18554" in text
    assert "pathDefaults:" in text
    assert "rtsp://" not in text
    assert not any(line.startswith("paths:") for line in text.splitlines())


def test_variabel_mtx_lama_tidak_terbawa(monkeypatch):
    monkeypatch.setenv("MTX_PATHS_LAMA_SOURCE", "rtsp://10.0.0.9/x")
    monkeypatch.setenv("CCTVAI_UJI", "tetap")
    env = hub.clean_environment()
    assert "MTX_PATHS_LAMA_SOURCE" not in env
    assert env["CCTVAI_UJI"] == "tetap"


def test_hub_yang_dihentikan_saat_menunggu_portnya_ikut_dimatikan(tmp_path, monkeypatch):
    # Ctrl+C dalam detik pertama, saat MediaMTX sudah menyala tetapi portnya belum siap: tanpa ini MediaMTX
    # tertinggal tanpa jendela, memegang port, dan perintah berikutnya ditolak.
    processes = []

    class RecordingProcess:
        def __init__(self, name, command, env=None):
            self.stopped = False
            processes.append(self)

        def start(self):
            pass

        def stop(self, timeout=10.0):
            self.stopped = True

    def interrupted(port, timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(hub, "ManagedProcess", RecordingProcess)
    monkeypatch.setattr(hub, "wait_port", interrupted)
    with pytest.raises(KeyboardInterrupt):
        hub.start_hub(tmp_path, [camera("depan")], port=free_port(), mediamtx="mediamtx-tiruan")
    assert [process.stopped for process in processes] == [True]


def test_port_terpakai_ditolak_dengan_pesan_jelas(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(16)
        port = busy.getsockname()[1]
        assert hub.port_open(port)
        with pytest.raises(KitError) as caught:
            hub.start_hub(tmp_path, [camera("depan")], port=port, mediamtx="tidak-dipakai")
    assert "sedang dipakai" in str(caught.value)
    assert not hub.wait_port(port, 0.5)


def test_menunggu_siaran_sampai_tersedia():
    answers = [ProbeError("not_found"), ProbeError("not_found"), INFO]

    def fake_probe(url, timeout_s):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert hub.wait_stream("rtsp://127.0.0.1:8554/depan", 10.0, probe_fn=fake_probe) is INFO


def test_menunggu_siaran_menyerah_setelah_batas_waktu():
    def fake_probe(url, timeout_s):
        raise ProbeError("not_found")

    with pytest.raises(KitError) as caught:
        hub.wait_stream("rtsp://127.0.0.1:8554/depan", 0.2, probe_fn=fake_probe)
    assert "belum tersedia" in str(caught.value)


def test_port_hub_terdaftar_supaya_dashboard_tidak_memakainya():
    assert hub.HUB_RTSP_PORT in HUB_PORTS
    assert hub.HUB_WEBRTC_PORT in HUB_PORTS


# Port 1024 ke atas yang tidak pernah dibuka browser: daftar "bad port" spesifikasi Fetch
# (https://fetch.spec.whatwg.org/#port-blocking) yang juga ada di kRestrictedPorts Chromium (net/base/port_util.cc).
# 6566 dan 10080 tidak ikut karena dulu bisa dibuka lagi lewat kebijakan perusahaan.
BROWSER_BLOCKED_PORTS = {1719, 1720, 1723, 2049, 3659, 4045, 5060, 5061, 6000, 6665, 6666, 6667, 6668, 6669, 6697}


@pytest.mark.parametrize("port", [hub.HUB_RTSP_PORT, hub.HUB_WEBRTC_PORT], ids=["rtsp", "whep"])
def test_port_hub_tidak_bisa_dibuka_halaman_web(port):
    # Hub tidak memakai kata sandi karena hanya mendengar di 127.0.0.1. Halaman web jahat tetap bisa mengarahkan
    # namanya ke 127.0.0.1 (DNS rebinding) lalu meminta tayangan lewat WHEP, atau lewat RTSP di dalam HTTP yang
    # dilayani MediaMTX di port RTSP-nya. Port yang ditolak browser menutup keduanya.
    assert port in BROWSER_BLOCKED_PORTS


def test_nama_jalur_web_dan_alamat_whep():
    assert hub.web_path("depan") == "depan-web"
    assert hub.whep_url("depan-kecil") == "http://127.0.0.1:6669/depan-kecil/whep"
    assert hub.whep_url("kasir2-web", port=18889) == "http://127.0.0.1:18889/kasir2-web/whep"


def test_jalur_web_disiapkan_untuk_semua_kamera_bila_diminta():
    env = hub.source_environment([camera("depan", SMALL), camera("kasir2")], web=True)
    assert env == {
        "MTX_PATHS_DEPAN_SOURCE": MAIN,
        "MTX_PATHS_DEPAN-KECIL_SOURCE": SMALL,
        "MTX_PATHS_DEPAN-WEB_SOURCE": "publisher",
        "MTX_PATHS_KASIR2_SOURCE": MAIN,
        "MTX_PATHS_KASIR2-WEB_SOURCE": "publisher",
    }


def test_webrtc_mati_bila_tidak_diminta(tmp_path):
    lines = hub.write_config(tmp_path, 18554).read_text(encoding="utf-8").splitlines()
    assert "webrtc: false" in lines
    assert not any(line.startswith("webrtcAddress") for line in lines)


def test_webrtc_bawaan_hanya_untuk_komputer_ini(tmp_path):
    options = hub.WebrtcOptions(http_port=18889, udp_port=18189)
    lines = hub.write_config(tmp_path, 18554, webrtc=options).read_text(encoding="utf-8").splitlines()
    for wanted in (
        "webrtc: true",
        "webrtcAddress: 127.0.0.1:18889",
        "webrtcEncryption: false",
        "webrtcLocalUDPAddress: 127.0.0.1:18189",
        'webrtcLocalTCPAddress: ""',
        "webrtcIPsFromInterfaces: false",
        "webrtcAdditionalHosts: [127.0.0.1]",
    ):
        assert wanted in lines
    assert "webrtc: false" not in lines


def test_webrtc_mode_lan_hanya_membuka_port_media(tmp_path):
    options = hub.WebrtcOptions(http_port=18889, udp_port=18189, lan=True)
    lines = hub.write_config(tmp_path, 18554, webrtc=options).read_text(encoding="utf-8").splitlines()
    # Permintaan sambungan tetap hanya dari komputer ini (lewat dashboard yang berkata sandi).
    assert "webrtcAddress: 127.0.0.1:18889" in lines
    assert "webrtcLocalUDPAddress: :18189" in lines
    assert "webrtcIPsFromInterfaces: true" in lines
    assert "webrtcAdditionalHosts: [127.0.0.1]" in lines


def test_port_webrtc_terpakai_ditolak_dengan_pesan_jelas(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(16)
        port = busy.getsockname()[1]
        options = hub.WebrtcOptions(http_port=port, udp_port=free_udp_port())
        with pytest.raises(KitError) as caught:
            hub.start_hub(tmp_path, [camera("depan")], port=free_port(), mediamtx="tidak-dipakai", webrtc=options)
    assert f"Port {port} " in str(caught.value)
    assert "sedang dipakai" in str(caught.value)
    assert not (tmp_path / "hub").exists()


def test_port_udp_webrtc_terpakai_ditolak_dengan_pesan_jelas(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("127.0.0.1", 0))
        port = busy.getsockname()[1]
        options = hub.WebrtcOptions(http_port=free_port(), udp_port=port)
        with pytest.raises(KitError) as caught:
            hub.start_hub(tmp_path, [camera("depan")], port=free_port(), mediamtx="tidak-dipakai", webrtc=options)
    assert f"Port UDP {port} " in str(caught.value)
    assert "sedang dipakai" in str(caught.value)
