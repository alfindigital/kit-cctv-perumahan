"""Dashboard web: tayangan langsung, Tampilan AI, kejadian hari ini, dan tombol gerak kamera.

Browser hanya berbicara dengan dashboard ini. Permintaan tayangan (WHEP) diteruskan ke hub MediaMTX di komputer ini,
jadi halaman dan API MediaMTX tetap tertutup dari jaringan.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import logging
import re
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Sequence

import httpx
import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .config import CameraConfig, Config, DashboardConfig
from .detect_loop import DetectionService, describe
from .errors import KitError
from .events import Change
from .hub import HUB_RTSP_PORT, WebrtcOptions, port_open, start_hub, whep_url
from .procs import shut_down
from .ptz import DIRECTIONS, PtzCamera, PtzPool
from .redact import redact
from .store import Event, Store
from .supervisor import check_writable
from .webstream import WebStreams

LOG = logging.getLogger("cctvai.dashboard")
WEB_DIR = Path(__file__).resolve().parents[1] / "web"
# Tanda bahwa perintah datang dari skrip dashboard. Situs lain bisa menyuruh browser mengirim formulir ke sini,
# tetapi tidak bisa menambahkan header buatan sendiri tanpa izin CORS, dan izin itu tidak pernah diberikan.
POST_HEADER = "X-Cctvai"
MAX_OFFER_BYTES = 64_000
EVENT_LIMIT = 100
WHEP_TIMEOUT_SECONDS = 10.0
START_TIMEOUT_SECONDS = 15.0
# Deteksi mengambil 1 sampai 2 gambar per detik. Gambar yang lebih tua dari ini berarti kamera berhenti mengirim.
AI_IMAGE_MAX_AGE_SECONDS = 10.0
# Hanya localhost atau alamat IP yang diterima. Nama lain ditolak, supaya situs asing yang namanya diarahkan ke
# komputer ini (DNS rebinding) tidak bisa membaca dashboard.
HOST_PATTERN = re.compile(r"(localhost|\d{1,3}(\.\d{1,3}){3})(:\d{1,5})?")
REALM = 'Basic realm="CCTV AI Kit", charset="UTF-8"'
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; "
        "media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


@dataclass
class DashboardParts:
    """Semua yang dipakai halaman. detection None berarti deteksi mati; sebabnya ada di detection_problem."""

    cameras: Sequence[CameraConfig]
    store: Store
    streams: WebStreams
    ptz: PtzPool
    detection: DetectionService | None
    detection_problem: str | None
    whep_port: int
    password: str
    data_dir: Path
    clock: Callable[[], datetime] = datetime.now


def server_host(settings: DashboardConfig) -> str:
    """Alamat yang didengarkan: komputer ini saja, atau semua jaringan bila buka_ke_lan = ya."""
    return "0.0.0.0" if settings.lan else "127.0.0.1"


def lan_address() -> str | None:
    """Alamat komputer ini di jaringan lokal (untuk dibuka dari HP), atau None bila tidak ketahuan."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            # Sambungan UDP tidak mengirim apa pun; ini hanya meminta sistem memilih kartu jaringan yang dipakai.
            route.connect(("192.0.2.1", 9))
            address = route.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def ready_message(settings: DashboardConfig, lan_ip: str | None) -> str:
    local = f"http://127.0.0.1:{settings.port}"
    if not settings.lan:
        return f"Dashboard siap. Buka di browser komputer ini: {local} . Tekan Ctrl+C untuk berhenti."
    if lan_ip:
        other = f"http://{lan_ip}:{settings.port}"
    else:
        other = f"http://ALAMAT-IP-KOMPUTER-INI:{settings.port} (lihat alamatnya dengan perintah ipconfig)"
    return (
        f"Dashboard siap. Buka di browser komputer ini: {local} , atau dari HP dan laptop lain di jaringan yang "
        f"sama: {other} . Masuk dengan kata sandi dashboard dari pengaturan. Bila Windows menanyakan izin jaringan "
        "(firewall) untuk python dan untuk mediamtx, izinkan keduanya untuk jaringan pribadi: python melayani "
        "halaman, mediamtx mengirim gambar tayangan. Tekan Ctrl+C untuk berhenti."
    )


def _password_matches(header: str, password: str) -> bool:
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    _, separator, given = decoded.partition(":")
    # Nama pengguna apa saja diterima; yang diperiksa hanya kata sandinya, dengan perbandingan waktu tetap.
    return bool(separator) and hmac.compare_digest(given.encode("utf-8"), password.encode("utf-8"))


def _refusal(request: Request, password: str) -> Response | None:
    """Jawaban penolakan bila permintaan tidak boleh dilayani, atau None bila boleh."""
    if not HOST_PATTERN.fullmatch(request.headers.get("host", "").lower()):
        return JSONResponse({"detail": "Buka dashboard lewat alamat IP atau localhost."}, status_code=400)
    if password and not _password_matches(request.headers.get("authorization", ""), password):
        return JSONResponse(
            {"detail": "Masukkan kata sandi dashboard."}, status_code=401, headers={"WWW-Authenticate": REALM}
        )
    if request.method not in ("GET", "HEAD") and request.headers.get(POST_HEADER) != "1":
        return JSONResponse({"detail": "Perintah ini hanya bisa dikirim dari halaman dashboard."}, status_code=403)
    return None


def _web_file(name: str, media_type: str) -> Response:
    return Response((WEB_DIR / name).read_bytes(), media_type=media_type)


def _event_item(event: Event, names: dict[str, str]) -> dict:
    return {
        "id": event.id,
        "camera": event.camera,
        "camera_name": names.get(event.camera, event.camera),
        "label": event.label,
        "started": f"{event.started_at:%H:%M:%S}",
        "ended": f"{event.ended_at:%H:%M:%S}" if event.ended_at is not None else None,
        "score": round(event.score * 100),
        "photo": f"/api/events/{event.id}/photo" if event.photo is not None else None,
    }


def create_app(parts: DashboardParts, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """Aplikasi web dashboard. transport hanya diganti oleh tes, untuk meniru hub."""
    # Halaman dokumentasi bawaan FastAPI dimatikan: memuat berkas dari internet dan membuka daftar API.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    cameras = {camera.key: camera for camera in parts.cameras}
    names = {camera.key: camera.name for camera in parts.cameras}
    photos = (parts.data_dir / "kejadian").resolve()

    def find(key: str) -> CameraConfig:
        camera = cameras.get(key)
        if camera is None:
            raise HTTPException(404, "Kamera ini tidak ada di pengaturan.")
        return camera

    def mover(camera: CameraConfig) -> PtzCamera:
        found = parts.ptz.get(camera.key)
        if found is None:
            raise HTTPException(
                409, f"Kamera {camera.name} belum diberi alamat ONVIF di pengaturan, jadi tidak bisa digerakkan."
            )
        return found

    def command(camera: CameraConfig, action: Callable[[PtzCamera], object]) -> Response:
        target = mover(camera)
        try:
            action(target)
        except KitError as exc:
            raise HTTPException(409, redact(str(exc))) from None
        return Response(status_code=204)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = _refusal(request, parts.password) or await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def page() -> Response:
        return _web_file("index.html", "text/html")

    @app.get("/app.js")
    def script() -> Response:
        return _web_file("app.js", "text/javascript")

    @app.get("/app.css")
    def style() -> Response:
        return _web_file("app.css", "text/css")

    @app.get("/api/status")
    def status() -> dict:
        found = parts.detection.status() if parts.detection is not None else {}
        listed = []
        for camera in parts.cameras:
            state = found.get(camera.key)
            live = parts.streams.path_for(camera.key) is not None
            listed.append(
                {
                    "key": camera.key,
                    "name": camera.name,
                    "online": state.online if state is not None else None,
                    "frames": state.frames if state is not None else 0,
                    "last_frame_at": state.last_frame_at if state is not None else None,
                    "problem": state.problem if state is not None else None,
                    "live": live,
                    # Dengan deteksi, gambar yang terus masuk menunjukkan kamera tersambung saat ini. Tanpa deteksi,
                    # yang diketahui hanya apakah kamera pernah mengirim gambar sejak program menyala.
                    "connected": state.online if state is not None else live,
                }
            )
        detection = {"running": parts.detection is not None, "problem": parts.detection_problem}
        return {"detection": detection, "cameras": listed}

    @app.get("/api/cameras/{key}/ai-image")
    def ai_image(key: str) -> Response:
        camera = find(key)
        latest = parts.detection.latest_image(camera.key) if parts.detection is not None else None
        if latest is None:
            raise HTTPException(404, "Belum ada gambar dari deteksi untuk kamera ini.")
        photo, taken_at = latest
        if parts.clock().timestamp() - taken_at > AI_IMAGE_MAX_AGE_SECONDS:
            since = datetime.fromtimestamp(taken_at).strftime("%H:%M:%S")
            message = f"Gambar dari kamera ini berhenti sejak pukul {since}. Kamera mungkin mati atau sambungannya putus."
            raise HTTPException(404, message)
        return Response(photo, media_type="image/jpeg")

    @app.post("/api/cameras/{key}/whep")
    async def whep(key: str, request: Request) -> Response:
        camera = find(key)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/sdp":
            raise HTTPException(415, "Permintaan tayangan harus berupa SDP (application/sdp).")
        offer = bytearray()
        async for chunk in request.stream():
            offer += chunk
            if len(offer) > MAX_OFFER_BYTES:
                raise HTTPException(413, "Permintaan tayangan terlalu besar.")
        path = parts.streams.path_for(camera.key)
        if path is None:
            raise HTTPException(
                503,
                f"Tayangan kamera {camera.name} belum siap: kamera belum mengirim gambar sejak program menyala. "
                "Dicoba lagi otomatis.",
            )
        try:
            async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=WHEP_TIMEOUT_SECONDS) as client:
                answer = await client.post(
                    whep_url(path, parts.whep_port), content=bytes(offer), headers={"Content-Type": "application/sdp"}
                )
        except httpx.HTTPError as exc:
            LOG.warning("Hub tidak menjawab permintaan tayangan kamera %s: %s", camera.name, exc)
            raise HTTPException(
                502,
                f"Tayangan kamera {camera.name} belum bisa diminta dari hub (MediaMTX) di komputer ini. "
                "Dicoba lagi otomatis.",
            ) from None
        if answer.status_code != 201:
            raise HTTPException(
                503,
                f"Hub belum bisa memutar tayangan kamera {camera.name} (kode {answer.status_code}). "
                "Dicoba lagi otomatis.",
            )
        # Alamat sesi (Location) dari hub tidak diteruskan: browser cukup menutup sambungannya.
        return Response(answer.content, status_code=201, media_type="application/sdp")

    @app.get("/api/cameras/{key}/ptz")
    def ptz(key: str) -> dict:
        camera = find(key)
        found = parts.ptz.get(camera.key)
        if found is None or not found.available():
            return {"available": False, "presets": []}
        try:
            presets = [{"token": item.token, "name": item.name} for item in found.presets()]
        except KitError as exc:
            LOG.warning("Daftar preset kamera %s belum bisa dibaca: %s", camera.name, exc)
            presets = []
        return {"available": True, "presets": presets}

    @app.post("/api/cameras/{key}/move", status_code=204)
    def move(key: str, body: dict = Body(...)) -> Response:
        camera = find(key)
        direction = body.get("direction")
        if not isinstance(direction, str) or direction not in DIRECTIONS:
            raise HTTPException(
                400, f'Arah gerak "{direction}" tidak dikenal. Arah yang bisa dipakai: {", ".join(DIRECTIONS)}.'
            )
        return command(camera, lambda target: target.move(direction))

    @app.post("/api/cameras/{key}/stop", status_code=204)
    def stop(key: str) -> Response:
        return command(find(key), lambda target: target.stop())

    @app.post("/api/cameras/{key}/preset", status_code=204)
    def preset(key: str, body: dict = Body(...)) -> Response:
        camera = find(key)
        token = body.get("token")
        try:
            known = {item.token for item in mover(camera).presets()}
        except KitError as exc:
            raise HTTPException(409, redact(str(exc))) from None
        if not isinstance(token, str) or token not in known:
            raise HTTPException(400, "Preset ini tidak ada di kamera.")
        return command(camera, lambda target: target.goto(token))

    @app.get("/api/events")
    def events() -> dict:
        start = datetime.combine(parts.clock().date(), datetime.min.time())
        found = parts.store.events_between(start, start + timedelta(days=1), limit=EVENT_LIMIT)
        return {"events": [_event_item(event, names) for event in found]}

    @app.get("/api/events/{event_id}/photo")
    def photo(event_id: int) -> Response:
        event = parts.store.get_event(event_id)
        if event is None or event.photo is None:
            raise HTTPException(404, "Kejadian ini tidak punya foto.")
        try:
            path = event.photo.resolve()
            # Hanya berkas di folder foto kejadian yang dikirim, walau catatannya diubah dari luar program.
            if not path.is_relative_to(photos):
                raise HTTPException(404, "Kejadian ini tidak punya foto.")
            content = path.read_bytes()
        except OSError:
            raise HTTPException(404, "Foto kejadian ini sudah tidak ada (mungkin sudah dibersihkan).") from None
        return Response(content, media_type="image/jpeg")

    return app


def report_event(camera: CameraConfig, change: Change, event: Event) -> None:
    LOG.info(describe(camera.name, change, event))


def check_dashboard_port(settings: DashboardConfig) -> None:
    """Tolak mulai bila port dashboard sedang dipakai program lain."""
    if port_open(settings.port):
        raise KitError(
            f"Port {settings.port} di komputer ini sedang dipakai program lain. Tutup program itu, atau pilih "
            "port lain lewat [dashboard] port di pengaturan.ini, contoh: port = 8090"
        )


class DashboardServer:
    """Server web dashboard di utasnya sendiri."""

    def __init__(self, parts: DashboardParts, settings: DashboardConfig) -> None:
        self._settings = settings
        self._server = uvicorn.Server(
            uvicorn.Config(
                create_app(parts),
                host=server_host(settings),
                port=settings.port,
                log_level="warning",
                log_config=None,
                access_log=False,
                server_header=False,
                proxy_headers=False,
                timeout_graceful_shutdown=5,
            )
        )
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        settings = self._settings
        self._thread = threading.Thread(target=self._server.run, name="dashboard", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not self._server.started and self._thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self._server.started:
            raise KitError(
                f"Dashboard tidak bisa dibuka di port {settings.port}. Pilih port lain lewat [dashboard] port di "
                "pengaturan.ini, atau jalankan ulang dengan catatan rinci: python -m cctvai --rinci dashboard"
            )
        LOG.info(ready_message(settings, lan_address() if settings.lan else None))

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10.0)


def run_dashboard(
    config: Config,
    stop: threading.Event,
    hub_port: int = HUB_RTSP_PORT,
    webrtc: WebrtcOptions | None = None,
    duration: float | None = None,
) -> None:
    """Hub (dengan WebRTC), deteksi, dan halaman web sampai stop disetel, durasi habis, atau Ctrl+C.

    Model yang gagal dimuat hanya mematikan deteksi; tayangan langsung dan tombol gerak tetap jalan.
    """
    config.require_cameras()
    check_writable(config.data_dir)
    settings = config.dashboard
    check_dashboard_port(settings)
    webrtc = webrtc or WebrtcOptions(lan=settings.lan)
    store: Store | None = None
    service: DetectionService | None = None
    hub = None
    streams: WebStreams | None = None
    ptz: PtzPool | None = None
    server: DashboardServer | None = None
    try:
        store = Store(config.data_dir / "cctvai.db")
        service = DetectionService(config, store, hub_port=hub_port, on_event=report_event)
        problem = None
        try:
            service.load()
        except KitError as exc:
            problem = redact(str(exc))
            service = None
            LOG.warning("Deteksi mati: %s Tayangan langsung dan tombol gerak tetap bisa dipakai.", problem)
        # Hub dinyalakan lebih dulu: bila portnya terpakai, kejadian milik perintah lain tidak ikut ditutup.
        hub = start_hub(config.data_dir, config.cameras, port=hub_port, webrtc=webrtc)
        if service is not None:
            service.start()
        streams = WebStreams(config.cameras, hub_port=hub_port)
        streams.start()
        ptz = PtzPool(config.cameras)
        parts = DashboardParts(
            cameras=config.cameras,
            store=store,
            streams=streams,
            ptz=ptz,
            detection=service,
            detection_problem=problem,
            whep_port=webrtc.http_port,
            password=settings.password,
            data_dir=config.data_dir,
        )
        server = DashboardServer(parts, settings)
        server.start()
        deadline = None if duration is None else time.monotonic() + duration
        try:
            while not stop.is_set() and (deadline is None or time.monotonic() < deadline):
                stop.wait(0.2)
        except KeyboardInterrupt:
            pass
        LOG.info("Menutup dashboard dengan rapi, tunggu sebentar...")
    finally:
        shut_down(
            None if server is None else server.stop,
            None if ptz is None else ptz.close,
            None if streams is None else streams.stop,
            None if service is None else service.stop,
            None if hub is None else hub.stop,
            None if store is None else store.close,
        )
