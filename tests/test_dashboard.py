"""Dashboard web diuji dengan memanggil aplikasinya langsung: tanpa server sungguhan, tanpa browser."""
from __future__ import annotations

import base64
import re
import signal
import socket
import threading
from datetime import datetime, timedelta

import httpx
import pytest

from cctvai import dashboard as dashboard_module
from cctvai import detect_loop
from cctvai.config import CameraConfig, DashboardConfig
from cctvai.dashboard import WEB_DIR, DashboardParts, create_app, ready_message, server_host
from cctvai.detect_loop import CameraStatus
from cctvai.errors import KitError
from cctvai.ptz import AUTO_STOP_SECONDS, PtzPool
from cctvai.store import Store
from fake_onvif import FakeOnvif
from helpers import AppClient, free_port, kit_config, whep_offer

BASE_URL = "http://127.0.0.1:8080"
POST = {"X-Cctvai": "1"}
SDP = {"X-Cctvai": "1", "Content-Type": "application/sdp"}
ANSWER = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
JPEG = b"\xff\xd8\xff\xe0gambar"
NOW = datetime(2026, 12, 17, 21, 0, 0)
CAMERAS = (
    CameraConfig(
        key="depan",
        name="Kamera Depan",
        rtsp_main="rtsp://192.168.1.50:554/utama",
        rtsp_small="rtsp://192.168.1.50:554/kecil",
    ),
    CameraConfig(key="gudang", name="Kamera Gudang", rtsp_main="rtsp://192.168.1.51:554/utama"),
)


class FakeStreams:
    def __init__(self, paths) -> None:
        self.paths = paths

    def path_for(self, key):
        return self.paths.get(key)


class FakeDetection:
    def __init__(self, images=None, statuses=None) -> None:
        self.images = images or {}
        self.statuses = statuses or {}

    def latest_image(self, key):
        return self.images.get(key)

    def status(self):
        return self.statuses


class NoPtz:
    def get(self, key):
        return None


def answering(status=201, seen=None):
    def upstream(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        headers = {"Content-Type": "application/sdp", "Location": "/depan-kecil/whep/sesi"}
        return httpx.Response(status, content=ANSWER.encode(), headers=headers)

    return httpx.MockTransport(upstream)


def basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def dashboard(tmp_path):
    stores = []

    def make(
        password="",
        detection="ada",
        problem=None,
        streams=None,
        ptz=None,
        transport=None,
        cameras=CAMERAS,
    ) -> AppClient:
        store = Store(tmp_path / "data" / "cctvai.db")
        stores.append(store)
        parts = DashboardParts(
            cameras=cameras,
            store=store,
            streams=streams or FakeStreams({"depan": "depan-kecil"}),
            ptz=ptz or NoPtz(),
            detection=FakeDetection() if detection == "ada" else detection,
            detection_problem=problem,
            whep_port=18889,
            password=password,
            data_dir=tmp_path / "data",
            clock=lambda: NOW,
        )
        client = AppClient(create_app(parts, transport=transport), base_url=BASE_URL)
        client.store = store
        client.data_dir = tmp_path / "data"
        return client

    yield make
    for store in stores:
        store.close()


def test_halaman_dan_berkasnya_tersaji_dengan_header_keamanan(dashboard):
    client = dashboard()
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "CCTV AI Kit" in page.text
    assert client.get("/app.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/app.css").headers["content-type"].startswith("text/css")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert client.get("/api/status").headers["cache-control"] == "no-store"


def test_halaman_tidak_memuat_apa_pun_dari_luar():
    # Tanpa CDN, font luar, atau skrip di dalam halaman: dashboard tetap jalan tanpa internet dan lolos CSP.
    for name in ("index.html", "app.js", "app.css"):
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, name
    page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert re.findall(r"<script[^>]*>", page) == ['<script src="/app.js" defer>']
    assert "style=" not in page


def test_setiap_elemen_yang_dipakai_skrip_ada_di_halaman():
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r"byId\('([a-z-]+)'\)", script))
    assert used
    assert sorted(name for name in used if f'id="{name}"' not in page) == []


def test_gerak_diulang_selama_tombol_ditahan_lebih_cepat_dari_rem_otomatis():
    # Program menghentikan kamera sendiri 5 detik sesudah perintah gerak terakhir. Selama tombol ditahan, halaman
    # mengulang perintah gerak paling lambat separuh waktu itu, supaya kamera tidak berhenti di tengah jalan.
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    repeat = re.search(r"^const MOVE_REPEAT_MS = (\d+);$", script, re.MULTILINE)
    assert repeat is not None
    assert 0 < int(repeat.group(1)) <= AUTO_STOP_SECONDS * 1000 / 2
    assert "setInterval(send, MOVE_REPEAT_MS)" in script
    # Ulangan dihentikan saat tombol dilepas dan saat tombol Berhenti ditekan.
    assert script.count("clearInterval(card.moveTimer)") == 2


def test_tayangan_yang_belum_tersambung_tidak_kosong_dan_gagalnya_memberi_petunjuk_firewall():
    # Jawaban WHEP belum berarti gambar mengalir. Pesan tayangan baru dihapus saat sambungan WebRTC benar-benar
    # tersambung. Sambungan yang gagal sebelum pernah tersambung (di mode LAN biasanya mediamtx belum diizinkan
    # firewall Windows) diberi petunjuk, bukan layar hitam lalu "menyambung lagi" tanpa sebab.
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    connect = script[script.index("async function connect(card)") : script.index("// Keadaan kamera dan deteksi.")]
    handler = connect[connect.index("peer.onconnectionstatechange") : connect.index("await peer.setLocalDescription")]
    assert connect.count("say(card, 'langsung', '')") == 1
    assert "connectionState === 'connected'" in handler and "say(card, 'langsung', '')" in handler
    assert "say(card, 'langsung', 'Menyambungkan tayangan...')" in connect
    unreachable = re.search(r"^const UNREACHABLE_TEXT =([^;]+);", script, re.MULTILINE)
    assert unreachable is not None
    assert "firewall" in unreachable.group(1) and "mediamtx" in unreachable.group(1)
    assert "UNREACHABLE_TEXT" in handler


def test_pesan_siap_mode_lan_menyebut_dua_program_yang_meminta_izin_firewall():
    # Windows meminta izin untuk python (halaman) dan mediamtx (gambar tayangan). Tanpa izin mediamtx, halaman
    # terbuka di HP tetapi tayangannya hitam.
    text = ready_message(DashboardConfig(port=8081, lan=True, password="sandi-uji-123"), "192.168.1.20")
    assert "python" in text and "mediamtx" in text
    assert text.isascii()


@pytest.mark.parametrize("host", ["localhost:8080", "127.0.0.1:8080", "192.168.1.20:8080", "localhost"])
def test_alamat_komputer_ini_dan_alamat_ip_diterima(dashboard, host):
    assert dashboard().get("/api/status", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8080", "127.0.0.1.nip.io:8080", "localhost.evil.example"])
def test_nama_host_asing_ditolak_supaya_situs_lain_tidak_bisa_menumpang(dashboard, host):
    reply = dashboard().get("/api/status", headers={"Host": host})
    assert reply.status_code == 400
    assert reply.headers["x-content-type-options"] == "nosniff"


def test_kata_sandi_diminta_bila_diisi(dashboard):
    client = dashboard(password="sandi-uji-123")
    refused = client.get("/")
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"].startswith("Basic ")
    assert client.get("/", headers=basic("siapa", "sandi-salah-1")).status_code == 401
    assert client.get("/", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer sandi-uji-123"}).status_code == 401
    assert client.get("/", headers=basic("pemilik", "sandi-uji-123")).status_code == 200
    assert client.get("/api/status", headers=basic("", "sandi-uji-123")).status_code == 200


def test_tanpa_kata_sandi_tidak_diminta_masuk(dashboard):
    assert dashboard().get("/").status_code == 200


def test_perintah_tanpa_tanda_dari_dashboard_ditolak(dashboard):
    # Situs lain bisa menyuruh browser mengirim formulir, tetapi tidak bisa menambah header khusus.
    client = dashboard(transport=answering())
    assert client.post("/api/cameras/depan/stop").status_code == 403
    assert client.post("/api/cameras/depan/whep", content=whep_offer(), headers={"Content-Type": "application/sdp"}).status_code == 403


def test_permintaan_tayangan_diteruskan_ke_hub_tanpa_alamat_sesi(dashboard):
    seen = []
    client = dashboard(transport=answering(seen=seen))
    reply = client.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP)
    assert reply.status_code == 201
    assert reply.headers["content-type"].startswith("application/sdp")
    assert reply.text == ANSWER
    assert "location" not in reply.headers
    [request] = seen
    assert str(request.url) == "http://127.0.0.1:18889/depan-kecil/whep"
    assert request.headers["content-type"] == "application/sdp"
    assert request.content.decode() == whep_offer()


def test_permintaan_tayangan_yang_tidak_bisa_dilayani(dashboard):
    client = dashboard(streams=FakeStreams({}), transport=answering())
    waiting = client.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP)
    assert waiting.status_code == 503
    assert "belum" in waiting.json()["detail"]
    assert client.post("/api/cameras/lobi/whep", content=whep_offer(), headers=SDP).status_code == 404
    plain = client.post("/api/cameras/depan/whep", content="x", headers={**POST, "Content-Type": "text/plain"})
    assert plain.status_code == 415
    assert client.post("/api/cameras/depan/whep", content="v" * 70000, headers=SDP).status_code == 413


def test_hub_yang_menolak_atau_tidak_menjawab(dashboard):
    refused = dashboard(transport=answering(status=404))
    reply = refused.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP)
    assert reply.status_code == 503
    assert "404" in reply.json()["detail"]

    def down(request):
        raise httpx.ConnectError("ditolak", request=request)

    silent = dashboard(transport=httpx.MockTransport(down))
    reply = silent.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP)
    assert reply.status_code == 502
    assert "hub" in reply.json()["detail"]


def test_gambar_ai_terbaru(dashboard):
    client = dashboard(detection=FakeDetection(images={"depan": (JPEG, NOW.timestamp())}))
    reply = client.get("/api/cameras/depan/ai-image")
    assert reply.status_code == 200
    assert reply.content == JPEG
    assert reply.headers["content-type"] == "image/jpeg"
    assert reply.headers["cache-control"] == "no-store"
    assert client.get("/api/cameras/gudang/ai-image").status_code == 404
    assert client.get("/api/cameras/lobi/ai-image").status_code == 404


def test_gambar_ai_yang_berhenti_diperbarui_tidak_ditampilkan_seolah_langsung(dashboard):
    # Kamera mati atau sambungannya putus: gambar terakhir tidak boleh terus tampil seolah masih langsung.
    fresh = (NOW - timedelta(seconds=9)).timestamp()
    stale = (NOW - timedelta(seconds=30)).timestamp()
    client = dashboard(detection=FakeDetection(images={"depan": (JPEG, fresh), "gudang": (JPEG, stale)}))
    assert client.get("/api/cameras/depan/ai-image").status_code == 200
    reply = client.get("/api/cameras/gudang/ai-image")
    assert reply.status_code == 404
    assert reply.json()["detail"] == (
        "Gambar dari kamera ini berhenti sejak pukul 20:59:30. Kamera mungkin mati atau sambungannya putus."
    )


def test_kamera_yang_putus_tidak_lagi_tersambung_walau_pernah_mengirim_gambar(dashboard):
    # Jalur tayangan tetap ada sesudah kamera pernah mengirim gambar, jadi tanda sambungan diambil dari deteksi.
    statuses = {"depan": CameraStatus(False, 40, NOW.timestamp() - 60)}
    camera = dashboard(detection=FakeDetection(statuses=statuses)).get("/api/status").json()["cameras"][0]
    assert (camera["live"], camera["connected"]) == (True, False)


def test_setiap_isian_keadaan_yang_dibaca_skrip_dikirim_server(dashboard):
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    used = set(re.findall(r"\bcamera\.([a-z_]+)", script))
    camera = dashboard().get("/api/status").json()["cameras"][0]
    # Tanda "Tersambung" mengikuti keputusan server, bukan tebakan dari isian lain.
    assert "connected" in used
    assert used <= set(camera)


def test_keadaan_kamera_dan_deteksi(dashboard):
    statuses = {
        "depan": CameraStatus(True, 12, 1765980843.0),
        "gudang": CameraStatus(False, 0, None, "Model deteksi gagal dijalankan: uji"),
    }
    client = dashboard(detection=FakeDetection(statuses=statuses))
    data = client.get("/api/status").json()
    assert data["detection"] == {"running": True, "problem": None}
    assert data["cameras"] == [
        {
            "key": "depan",
            "name": "Kamera Depan",
            "online": True,
            "frames": 12,
            "last_frame_at": 1765980843.0,
            "problem": None,
            "live": True,
            "connected": True,
        },
        {
            "key": "gudang",
            "name": "Kamera Gudang",
            "online": False,
            "frames": 0,
            "last_frame_at": None,
            "problem": "Model deteksi gagal dijalankan: uji",
            "live": False,
            "connected": False,
        },
    ]


def test_deteksi_mati_tetap_melayani_tayangan(dashboard):
    problem = "Model deteksi 'ringan' belum ada. Jalankan dulu: python -m cctvai pasang"
    client = dashboard(detection=None, problem=problem, transport=answering())
    data = client.get("/api/status").json()
    assert data["detection"] == {"running": False, "problem": problem}
    assert data["cameras"][0]["online"] is None
    assert data["cameras"][0]["live"] is True
    # Tanpa deteksi, yang diketahui hanya apakah kamera pernah mengirim gambar sejak program menyala.
    assert [camera["connected"] for camera in data["cameras"]] == [True, False]
    assert client.get("/api/cameras/depan/ai-image").status_code == 404
    assert client.post("/api/cameras/depan/whep", content=whep_offer(), headers=SDP).status_code == 201


def test_kejadian_hari_ini_terbaru_dulu_dengan_foto(dashboard):
    client = dashboard()
    store = client.store
    morning = datetime(2026, 12, 17, 8, 0, 0)
    photo = client.data_dir / "kejadian" / "2026-12-17" / "depan-080000-orang.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(JPEG)
    first = store.add_event("depan", "orang", morning, 0.87, photo=photo)
    store.end_event(first.id, morning + timedelta(seconds=22))
    second = store.add_event("gudang", "mobil", morning + timedelta(hours=1), 0.66)
    store.add_event("depan", "motor", morning - timedelta(days=1), 0.9)
    events = client.get("/api/events").json()["events"]
    assert [(item["camera"], item["label"]) for item in events] == [("gudang", "mobil"), ("depan", "orang")]
    newest, older = events
    assert older == {
        "id": first.id,
        "camera": "depan",
        "camera_name": "Kamera Depan",
        "label": "orang",
        "started": "08:00:00",
        "ended": "08:00:22",
        "score": 87,
        "photo": f"/api/events/{first.id}/photo",
    }
    assert newest["ended"] is None
    assert newest["photo"] is None
    shown = client.get(older["photo"])
    assert shown.content == JPEG
    assert shown.headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/events/{second.id}/photo").status_code == 404
    assert client.get("/api/events/99999/photo").status_code == 404
    photo.unlink()
    assert client.get(older["photo"]).status_code == 404


def test_foto_di_luar_folder_kejadian_tidak_dikirim(dashboard):
    # Catatan yang diubah dari luar program tidak boleh membuat dashboard mengirim berkas lain.
    client = dashboard()
    other = client.data_dir / "pengaturan-lain.txt"
    other.write_bytes(b"bukan foto")
    event = client.store.add_event("depan", "orang", datetime(2026, 12, 17, 8, 0, 0), 0.9, photo=other)
    assert client.get(f"/api/events/{event.id}/photo").status_code == 404

@pytest.fixture
def onvif_camera():
    fake = FakeOnvif()
    yield fake
    fake.close()


def test_tombol_gerak_menggerakkan_kamera_lewat_onvif(dashboard, onvif_camera):
    cameras = (
        CameraConfig(
            "depan",
            "Kamera Depan",
            "rtsp://192.168.1.50:554/utama",
            onvif_url=onvif_camera.url,
            onvif_user="admin",
            onvif_password="rahasia",
        ),
        CameraConfig("gudang", "Kamera Gudang", "rtsp://192.168.1.51:554/utama"),
    )
    pool = PtzPool(cameras)
    try:
        client = dashboard(cameras=cameras, ptz=pool)
        assert client.get("/api/cameras/depan/ptz").json() == {
            "available": True,
            "presets": [{"token": "1", "name": "Pintu masuk"}, {"token": "2", "name": "Kasir"}],
        }
        assert client.get("/api/cameras/gudang/ptz").json() == {"available": False, "presets": []}
        assert client.post("/api/cameras/depan/move", json={"direction": "kiri"}, headers=POST).status_code == 204
        assert client.post("/api/cameras/depan/stop", headers=POST).status_code == 204
        assert client.post("/api/cameras/depan/preset", json={"token": "2"}, headers=POST).status_code == 204
        assert onvif_camera.moves == [("utama", -0.5, 0.0, None)]
        assert onvif_camera.stops == ["utama"]
        assert onvif_camera.gotos == [("utama", "2")]
        assert client.post("/api/cameras/depan/preset", json={"token": "9"}, headers=POST).status_code == 400
        wrong = client.post("/api/cameras/depan/move", json={"direction": "putar"}, headers=POST)
        assert wrong.status_code == 400
        assert "putar" in wrong.json()["detail"]
        assert client.post("/api/cameras/gudang/move", json={"direction": "kiri"}, headers=POST).status_code == 409
        assert client.get("/api/cameras/lobi/ptz").status_code == 404
    finally:
        pool.close()


def test_kamera_yang_tidak_bisa_dihubungi_dilaporkan_tanpa_jejak_galat(dashboard):
    cameras = (
        CameraConfig(
            "depan",
            "Kamera Depan",
            "rtsp://192.168.1.50:554/utama",
            onvif_url="http://127.0.0.1:9/onvif/device_service",
            onvif_user="admin",
            onvif_password="rahasia",
        ),
    )
    pool = PtzPool(cameras)
    try:
        client = dashboard(cameras=cameras, ptz=pool)
        assert client.get("/api/cameras/depan/ptz").json() == {"available": False, "presets": []}
        reply = client.post("/api/cameras/depan/move", json={"direction": "kiri"}, headers=POST)
        assert reply.status_code == 409
        assert "belum bisa dihubungi" in reply.json()["detail"]
        assert "rahasia" not in reply.text
    finally:
        pool.close()


def test_alamat_server_lokal_atau_lan():
    assert server_host(DashboardConfig()) == "127.0.0.1"
    assert server_host(DashboardConfig(lan=True, password="sandi-uji-123")) == "0.0.0.0"


def test_pesan_siap_untuk_komputer_ini_saja():
    text = ready_message(DashboardConfig(port=8080), None)
    assert "http://127.0.0.1:8080" in text
    assert "jaringan" not in text
    assert "Ctrl+C" in text
    assert text.isascii()


def test_pesan_siap_untuk_jaringan_lokal_tanpa_membuka_kata_sandi():
    text = ready_message(DashboardConfig(port=8081, lan=True, password="sandi-uji-123"), "192.168.1.20")
    assert "http://127.0.0.1:8081" in text and "http://192.168.1.20:8081" in text
    assert "firewall" in text
    assert "sandi-uji-123" not in text
    assert text.isascii()


def test_pesan_siap_bila_alamat_jaringan_tidak_ketahuan():
    text = ready_message(DashboardConfig(port=8081, lan=True, password="sandi-uji-123"), None)
    assert "ipconfig" in text
    assert text.isascii()


def test_port_dashboard_yang_terpakai_ditolak_sebelum_hub_menyala(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard_module, "start_hub", lambda *args, **kwargs: started.append(args))
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        config = kit_config(tmp_path / "data", dashboard=DashboardConfig(port=port))
        with pytest.raises(KitError) as caught:
            dashboard_module.run_dashboard(config, threading.Event(), duration=0.1)
    assert f"Port {port} " in str(caught.value) and "sedang dipakai" in str(caught.value)
    assert started == []


@pytest.mark.parametrize("trouble", ["ctrl_c_kedua", "galat"])
def test_penutupan_dashboard_tetap_mematikan_hub(tmp_path, monkeypatch, trouble):
    # Pembeli yang tidak sabar menekan Ctrl+C lagi saat dashboard sedang menutup, atau satu langkah penutupan
    # gagal: hub (MediaMTX) tetap harus dihentikan, supaya tidak tertinggal memegang port.
    closed = []

    class Hub:
        def stop(self):
            closed.append("hub")

    class TroubledStreams:
        def __init__(self, cameras, hub_port):
            pass

        def start(self):
            pass

        def path_for(self, key):
            return None

        def stop(self):
            closed.append("tayangan")
            if trouble == "galat":
                raise RuntimeError("FFmpeg macet")
            signal.raise_signal(signal.SIGINT)

    def no_model(detect, data_dir):
        raise KitError("Model deteksi 'ringan' belum ada.")

    monkeypatch.setattr(detect_loop, "load_detector", no_model)
    monkeypatch.setattr(dashboard_module, "start_hub", lambda *args, **kwargs: Hub())
    monkeypatch.setattr(dashboard_module, "WebStreams", TroubledStreams)
    config = kit_config(tmp_path / "data", dashboard=DashboardConfig(port=free_port()))
    try:
        dashboard_module.run_dashboard(config, threading.Event(), duration=0.1)
    except (KeyboardInterrupt, RuntimeError):
        pass  # kode lama: penutupan terpotong di tengah jalan
    assert closed == ["tayangan", "hub"]


def test_dashboard_yang_ditolak_hub_tidak_menutup_kejadian_yang_berjalan(tmp_path, monkeypatch):
    # Sama seperti perintah deteksi: dashboard kedua yang ditolak karena port hub terpakai tidak boleh
    # menutup kejadian milik perintah pertama yang masih berjalan.
    config = kit_config(tmp_path / "data", dashboard=DashboardConfig(port=free_port()))
    store = Store(config.data_dir / "cctvai.db")
    running = store.add_event("depan", "orang", datetime(2026, 12, 17, 8, 0, 0), 0.7)
    store.close()

    def busy_hub(*args, **kwargs):
        raise KitError("Port 8554 di komputer ini sedang dipakai program lain.")

    monkeypatch.setattr(detect_loop, "load_detector", lambda detect, data_dir: object())
    monkeypatch.setattr(dashboard_module, "start_hub", busy_hub)
    with pytest.raises(KitError):
        dashboard_module.run_dashboard(config, threading.Event(), duration=0.1)
    store = Store(config.data_dir / "cctvai.db")
    try:
        assert store.get_event(running.id).ended_at is None
    finally:
        store.close()
