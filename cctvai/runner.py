"""Perintah jalan: perekam, deteksi, alarm, rekap harian, dashboard, dan bot perintah dalam satu proses dengan satu hub."""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Mapping

from . import __version__
from . import recap as recap_module
from .alarm import Alarm
from .bot import BotCommands
from .config import CameraConfig, Config
from .dashboard import DashboardParts, DashboardServer, check_dashboard_port, report_event
from .detect_loop import CameraStatus, DetectionService
from .errors import KitError
from .hub import BUSY_HINT, HUB_RTSP_PORT, WebrtcOptions, local_url, port_open, start_hub, udp_port_free
from .outbox import Outbox
from .probe import StreamInfo, probe
from .procs import shut_down
from .ptz import PtzPool
from .recap import LAST_RECAP_KEY, RETRY_LIMIT_HOURS, RETRY_MINUTES, RecapService, next_recap_at
from .recap_plan import MONTHS
from .redact import redact
from .sender import IncomingMessage, SendError, TelegramSender
from .store import HELD, NEW, Store
from .supervisor import LOOP_SECONDS, RecordingService, check_writable, verify_telegram, _pause
from .tools import find_ffmpeg
from .upload_policy import EventUploadPolicy
from .uploader import Uploader
from .webstream import WebStreams

LOG = logging.getLogger("cctvai.runner")

RECAP_JOIN_SECONDS = 30.0
HEARTBEAT_SECONDS = 60.0
FIRST_RUN_KEY = "jalan_pertama"
FRESH_IMAGE_SECONDS = 10.0
SNAPSHOT_SECONDS = 15.0
STATUS_LIMIT = 3900
GIGABYTE = 1024**3
_FIRST_LABELS = ("orang", "mobil", "motor")
_FOOTNOTE = "Hitungan di atas adalah jumlah kejadian, bukan jumlah orang atau kendaraan yang berbeda."


def _ascii(text: str) -> str:
    return redact(text).encode("ascii", "replace").decode("ascii")


def _span(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    return f"{minutes // 60} jam {minutes % 60} menit"


def _moment(value: datetime) -> str:
    return f"{value.day} {MONTHS[value.month - 1]} {value:%H:%M}"


def _label_order(label: str) -> tuple[int, str]:
    return (_FIRST_LABELS.index(label), label) if label in _FIRST_LABELS else (len(_FIRST_LABELS), label)


def _detection_word(detection: Mapping[str, CameraStatus] | None, key: str) -> str:
    if detection is None:
        return "mati"
    state = detection.get(key)
    if state is None:
        return "mati"
    return "tersambung" if state.online else "terputus"


def _camera_line(
    camera: CameraConfig,
    recording: Mapping[str, bool],
    detection: Mapping[str, CameraStatus] | None,
    counts_today: Mapping[str, Mapping[str, int]],
) -> str:
    found = counts_today.get(camera.key) or {}
    listed = ", ".join(f"{label} {found[label]}" for label in sorted(found, key=_label_order) if found[label] > 0)
    events = f"kejadian hari ini: {listed}" if listed else "belum ada kejadian hari ini"
    rec = "ya" if recording.get(camera.key) else "tidak"
    return f"- {camera.name}: merekam {rec}, deteksi {_detection_word(detection, camera.key)}, {events}"


def status_text(
    config: Config,
    now: datetime,
    started_at: datetime,
    recording: Mapping[str, bool],
    detection: Mapping[str, CameraStatus] | None,
    counts_today: Mapping[str, Mapping[str, int]],
    clip_counts: Mapping[str, int],
    free_gb: float | None,
    last_recap: datetime | None,
    next_recap: datetime,
    detection_problem: str | None = None,
) -> str:
    """Jawaban /status dalam ASCII, di bawah batas panjang pesan Telegram."""
    waiting = clip_counts.get(NEW, 0)
    held = clip_counts.get(HELD, 0)
    queue = f"Antrean unggah: {waiting} klip menunggu" + (f", {held} ditahan." if held else ".")
    disk = f"Sisa disk: {free_gb:.1f} GB." if free_gb is not None else "Sisa disk: tidak diketahui."
    last = _moment(last_recap) if last_recap is not None else "belum pernah"
    head = [f"cctvai {__version__}", f"Lama berjalan: {_span((now - started_at).total_seconds())}.", "Kamera:"]
    tail = [queue, disk, f"Rekap terjadwal terakhir: {last}. Berikutnya: {_moment(next_recap)}."]
    if detection_problem:
        tail.append(f"Deteksi mati: {detection_problem}")
    tail.append(_FOOTNOTE)
    lines = [_camera_line(camera, recording, detection, counts_today) for camera in config.cameras]
    shown = list(lines)
    while True:
        extra = [f"dan {len(lines) - len(shown)} kamera lain"] if len(shown) < len(lines) else []
        text = _ascii("\n".join(head + shown + extra + tail))
        if len(text) <= STATUS_LIMIT or not shown:
            return text
        shown.pop()


def snapshot(camera: CameraConfig, hub_port: int, ffmpeg: str | None = None, timeout: float = SNAPSHOT_SECONDS) -> bytes:
    """Satu gambar JPEG terbaru dari hub (jalur kecil bila ada), diambil FFmpeg."""
    url = local_url(camera.key, small=bool(camera.rtsp_small), port=hub_port)
    command = [ffmpeg or find_ffmpeg(), "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", url]
    command += ["-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise KitError(f"Foto dari {camera.name} belum bisa diambil: kamera tidak mengirim gambar dalam {timeout:g} detik.") from None
    except OSError as exc:
        raise KitError(f"Foto dari {camera.name} belum bisa diambil: FFmpeg tidak bisa dijalankan ({exc.strerror or exc}).") from None
    if result.returncode != 0 or not result.stdout:
        raise KitError(f"Foto dari {camera.name} belum bisa diambil: kamera belum mengirim gambar. Coba lagi sebentar lagi.")
    return result.stdout


class RecapClock:
    """Jadwal rekap harian: kapan jatuh tempo, dan kapan mencoba lagi bila pengiriman gagal.

    Rekap yang jadwalnya terlewat karena jalan tidak berjalan (komputer mati) langsung jatuh tempo saat jalan menyala.
    last_recap adalah rekap terjadwal terakhir yang berhasil, atau saat jalan pertama kali menyala penuh bila belum
    pernah ada; None berarti jalan belum pernah menyala penuh, jadi rekap pertama menunggu jadwal.
    Percobaan ulang dibatasi RETRY_LIMIT_HOURS sejak kegagalan pertama, bukan sejak jadwal, supaya rekap yang tertunda
    karena komputer tidur tetap dicoba lagi bila gagal saat bangun.
    """

    def __init__(self, at_minutes: int, now: datetime, last_recap: datetime | None = None) -> None:
        self._at_minutes = at_minutes
        self._failing_since: datetime | None = None
        self.next_at = next_recap_at(now, at_minutes)
        if last_recap is not None and last_recap < self.next_at - timedelta(days=1):
            self.next_at = now

    def due(self, now: datetime) -> bool:
        return now >= self.next_at

    def done(self, success: bool, now: datetime) -> None:
        if not success:
            if self._failing_since is None:
                self._failing_since = now
            retry = now + timedelta(minutes=RETRY_MINUTES)
            if retry <= self._failing_since + timedelta(hours=RETRY_LIMIT_HOURS):
                self.next_at = retry
                return
        self._failing_since = None
        self.next_at = next_recap_at(now, self._at_minutes)


class Heartbeat:
    """Detak jalan tiap HEARTBEAT_SECONDS untuk catatan jam tidak terpantau di rekap.

    Utas sendiri, supaya unggahan yang lambat di putaran perekam tidak terbaca sebagai komputer tidur.
    """

    def __init__(self, store: Store, clock: Callable[[], datetime]) -> None:
        self._store = store
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        recap_module.beat(self._store, self._clock())
        self._thread = threading.Thread(target=self._loop, name="detak", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                recap_module.beat(self._store, self._clock())
            except Exception:  # detak yang gagal dicatat dicoba lagi pada detak berikutnya
                LOG.exception("Detak jalan gagal dicatat.")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


def _verify_more_chats(sender, config: Config) -> None:
    """chat_alarm dan chat_rekap yang salah menghentikan jalan saat mulai, sama seperti chat_arsip dan chat_pemilik.

    Internet putus tidak: verify_telegram sudah memberi peringatan, dan alarm serta rekap menunggu di antrean.
    """
    known = {config.telegram.chat_owner, config.telegram.chat_archive}
    for key, chat_id in (("chat_alarm", config.telegram.chat_alarm), ("chat_rekap", config.telegram.chat_recap)):
        if chat_id is None or chat_id in known:
            continue
        try:
            sender.chat_info(chat_id)
        except SendError as exc:
            if exc.kind == "chat":
                raise KitError(f"[telegram] {key} = {chat_id}: {exc}") from None
            return


def _check_ports(hub_port: int, webrtc: WebrtcOptions) -> None:
    """Tolak mulai bila port hub dipakai program lain, sebelum Store dibuka dan sebelum apa pun menyala."""
    busy = [f"Port {hub_port}"] if port_open(hub_port) else []
    if port_open(webrtc.http_port):
        busy.append(f"Port {webrtc.http_port}")
    if not udp_port_free(webrtc.udp_port, webrtc.udp_host):
        busy.append(f"Port UDP {webrtc.udp_port}")
    if busy:
        raise KitError(f"{' dan '.join(busy)} di komputer ini sedang dipakai program lain. {BUSY_HINT}")


def run_all(
    config: Config,
    stop: threading.Event,
    hub_port: int = HUB_RTSP_PORT,
    webrtc: WebrtcOptions | None = None,
    duration: float | None = None,
    sender_factory: Callable[[str], TelegramSender] = TelegramSender,
    probe_fn: Callable[..., StreamInfo] = probe,
    free_bytes: Callable[[Path], int] | None = None,
    clock: Callable[[], datetime] = datetime.now,
) -> dict[str, int]:
    """Jalankan semua bagian sampai stop disetel, durasi habis, atau Ctrl+C. Hasil: jumlah klip per status."""
    config.require_cameras()
    config.require_telegram()
    config.require_owner()
    check_writable(config.data_dir)
    settings = config.dashboard
    check_dashboard_port(settings)
    webrtc = webrtc or WebrtcOptions(lan=settings.lan)
    _check_ports(hub_port, webrtc)
    owner = config.telegram.chat_owner
    token = config.telegram.token
    names = {camera.key: camera.name for camera in config.cameras}
    started_at = clock()
    free = free_bytes or (lambda folder: shutil.disk_usage(folder).free)

    store: Store | None = None
    senders: list[TelegramSender] = []
    outbox: Outbox | None = None
    detection: DetectionService | None = None
    policy: EventUploadPolicy | None = None
    hub = None
    recording: RecordingService | None = None
    recording_started = False
    streams: WebStreams | None = None
    ptz: PtzPool | None = None
    server: DashboardServer | None = None
    bot: BotCommands | None = None
    heartbeat: Heartbeat | None = None
    recap_thread: threading.Thread | None = None
    outcome: dict[str, bool] = {}
    result: dict[str, int] = {}
    try:
        store = Store(config.data_dir / "cctvai.db")
        for _ in range(3):
            senders.append(sender_factory(token))
        upload_sender, queue_sender, bot_sender = senders
        verify_telegram(upload_sender, config)
        _verify_more_chats(upload_sender, config)
        outbox = Outbox(store, queue_sender, clock=clock, owner_chat=owner)
        outbox.start()
        alarm = Alarm(config, outbox)

        def on_event(camera, change, event) -> None:
            report_event(camera, change, event)
            alarm.on_event(camera, change, event)

        detection = DetectionService(config, store, hub_port=hub_port, on_event=on_event)
        problem: str | None = None
        try:
            detection.load()
        except KitError as exc:
            problem = redact(str(exc))
            detection = None
            LOG.warning("Deteksi mati: %s", problem)

        hub = start_hub(config.data_dir, config.cameras, port=hub_port, webrtc=webrtc)
        policy = EventUploadPolicy(
            store,
            config.record.clip_seconds,
            detection.status if detection is not None else None,
            lambda now: recap_module.recap_since(store, now),
            clock=clock,
        )
        uploader = Uploader(
            store,
            upload_sender,
            config.archive_chat,
            names,
            config.data_dir,
            keep_hours=config.record.keep_local_hours,
            min_free_gb=config.record.min_free_gb,
            notify_chat=owner,
            probe_fn=probe_fn,
            clock=clock,
            free_bytes=free_bytes,
            notify_fn=outbox.notify,
            choose=policy.choose if config.record.upload_mode == "kejadian" else None,
            hold=policy.hold,
        )
        recording = RecordingService(config, store, uploader, hub_port=hub_port, probe_fn=probe_fn)
        recording.start()
        recording_started = True
        if detection is not None:
            detection.start()
        streams = WebStreams(config.cameras, hub_port=hub_port)
        streams.start()
        ptz = PtzPool(config.cameras)
        parts = DashboardParts(
            cameras=config.cameras,
            store=store,
            streams=streams,
            ptz=ptz,
            detection=detection,
            detection_problem=problem,
            whep_port=webrtc.http_port,
            password=settings.password,
            data_dir=config.data_dir,
            clock=clock,
        )
        server = DashboardServer(parts, settings)
        server.start()

        # Rekap saat deteksi mati tetap dikirim dengan sebabnya, supaya "tidak ada kejadian" tidak dikira aman.
        recap_note = None
        if problem is not None:
            recap_note = (
                f"Deteksi mati: {problem.rstrip('.')}. Kejadian sejak jalan dinyalakan tidak tercatat, jadi rekap ini "
                "belum lengkap."
            )
        scheduled_recap = RecapService(config, store, upload_sender, clock=clock, note=recap_note)
        manual_recap = RecapService(config, store, bot_sender, clock=clock, note=recap_note)
        recap_clock = RecapClock(config.recap.at_minutes, clock(), last_recap=_recap_reference(store))

        def handle_status(message: IncomingMessage) -> None:
            now = clock()
            day = datetime.combine(now.date(), datetime.min.time())
            counts_today = {key: store.count_events_by_label(day, now, key) for key in names}
            try:
                free_gb: float | None = free(config.data_dir) / GIGABYTE
            except OSError:
                free_gb = None
            text = status_text(
                config,
                now,
                started_at,
                {key: recording.recording(key) for key in names},
                detection.status() if detection is not None else None,
                counts_today,
                store.counts(),
                free_gb,
                _last_recap(store),
                recap_clock.next_at,
                problem,
            )
            bot_sender.send_message(message.chat_id, text)

        def handle_photo(message: IncomingMessage) -> None:
            for camera in config.cameras:
                try:
                    data, taken = _picture(camera)
                except KitError as exc:
                    bot_sender.send_message(message.chat_id, redact(str(exc)))
                    continue
                bot_sender.send_photo(message.chat_id, data, f"{camera.name} pukul {taken:%H:%M:%S}")

        def _picture(camera: CameraConfig) -> tuple[bytes, datetime]:
            latest = detection.latest_image(camera.key) if detection is not None else None
            if latest is not None and clock().timestamp() - latest[1] < FRESH_IMAGE_SECONDS:
                return latest[0], datetime.fromtimestamp(latest[1])
            return snapshot(camera, hub_port), clock()

        def handle_recap(message: IncomingMessage) -> None:
            bot_sender.send_message(message.chat_id, "Sedang menyusun rekap, tunggu sebentar.")
            manual_recap.run(message.chat_id, scheduled=False)

        def recap_work() -> None:
            try:
                scheduled_recap.run(config.recap_chat, scheduled=True)
                outcome["ok"] = True
            except Exception as exc:  # galat apa pun berarti rekap dicoba lagi menurut RecapClock
                LOG.warning("Rekap terjadwal gagal dan akan dicoba lagi: %s", redact(f"{type(exc).__name__}: {exc}"))
                outcome["ok"] = False

        bot = BotCommands(bot_sender, owner, {"status": handle_status, "foto": handle_photo, "rekap": handle_recap})
        bot.start()
        heartbeat = Heartbeat(store, clock)
        heartbeat.start()
        if _stored_time(store, FIRST_RUN_KEY) is None:
            # Dicatat sesudah semua bagian menyala, supaya jalan yang gagal menyala tidak menjadi acuan rekap susulan.
            store.set_value(FIRST_RUN_KEY, clock().isoformat(timespec="seconds"))
        if problem is not None:
            # Dikabarkan sesudah semua bagian menyala: bila jalan gagal menyala, "rekaman tetap jalan" tidak benar.
            outbox.notify(
                f"Deteksi mati: {problem.rstrip('.')}. Rekaman dan unggahan tetap jalan, tetapi alarm tidak berjalan "
                "dan rekap tidak memuat kejadian baru sampai masalahnya dibereskan."
            )
        LOG.info("Semua bagian berjalan. Tekan Ctrl+C untuk berhenti.")

        deadline = None if duration is None else time.monotonic() + duration
        try:
            while not stop.is_set() and (deadline is None or time.monotonic() < deadline):
                try:
                    if recap_thread is not None and not recap_thread.is_alive():
                        recap_thread.join()
                        recap_thread = None
                        recap_clock.done(outcome.get("ok", False), clock())
                    if recap_thread is None and recap_clock.due(clock()):
                        outcome.clear()
                        recap_thread = threading.Thread(target=recap_work, name="rekap", daemon=True)
                        recap_thread.start()
                    recording.run_round()
                except Exception:
                    LOG.exception("Satu putaran kerja gagal dan akan diulang.")
                wait = LOOP_SECONDS if deadline is None else min(LOOP_SECONDS, max(0.0, deadline - time.monotonic()))
                _pause(stop, wait)
        except KeyboardInterrupt:
            pass
        LOG.info("Menutup semuanya dengan rapi, tunggu sebentar...")
    finally:

        def close_outbox() -> None:
            try:
                outbox.flush_once()
            finally:
                outbox.stop()

        def join_recap() -> None:
            if recap_thread is not None:
                recap_thread.join(RECAP_JOIN_SECONDS)

        def stop_detection() -> None:
            # Klip sisa saat penutupan diputuskan dari kejadian yang sudah tercatat (mode kejadian), bukan dikirim semua.
            if policy is not None:
                policy.detection_stopped(detection.status())
            detection.stop()

        def grab_counts() -> None:
            result.update(store.counts())

        shut_down(
            None if heartbeat is None else heartbeat.stop,
            None if bot is None else bot.stop,
            None if server is None else server.stop,
            None if ptz is None else ptz.close,
            None if streams is None else streams.stop,
            None if detection is None else stop_detection,
            None if recording is None else recording.stop,
            recording.finish if recording_started else None,
            None if store is None else grab_counts,
            join_recap,
            None if hub is None else hub.stop,
            None if outbox is None else close_outbox,
            *[sender.close for sender in senders],
            None if store is None else store.close,
        )
    return result


def _last_recap(store: Store) -> datetime | None:
    return _stored_time(store, LAST_RECAP_KEY)


def _recap_reference(store: Store) -> datetime | None:
    """Acuan rekap susulan: rekap terjadwal terakhir yang berhasil, atau saat jalan pertama kali menyala penuh."""
    last = _last_recap(store)
    return last if last is not None else _stored_time(store, FIRST_RUN_KEY)


def _stored_time(store: Store, key: str) -> datetime | None:
    raw = store.get_value(key)
    if raw is None:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # Catatan berzona waktu dianggap rusak, sama seperti recap_since.
    return moment if moment.tzinfo is None else None
