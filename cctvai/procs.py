"""Menjalankan program luar (FFmpeg, MediaMTX) dan menyalakannya lagi bila mati."""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .errors import KitError
from .redact import redact

LOG = logging.getLogger(__name__)
BACKOFF_SECONDS: tuple[float, ...] = (1, 2, 5, 10, 30)
STABLE_SECONDS = 60.0


def next_delay(failures: int, backoff: Sequence[float] = BACKOFF_SECONDS) -> float:
    """Jeda sebelum mencoba lagi: makin sering gagal makin lama, sampai nilai terakhir."""
    return backoff[min(failures, len(backoff) - 1)]


class ManagedProcess:
    """Satu proses luar yang dijaga tetap hidup sampai stop() dipanggil."""

    def __init__(
        self,
        name: str,
        command: Sequence[str] | Callable[[], Sequence[str]],
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        quit_input: bytes | None = None,
        on_line: Callable[[str], None] | None = None,
        on_restart: Callable[[int | None, float], None] | None = None,
        backoff: Sequence[float] = BACKOFF_SECONDS,
        stable_seconds: float = STABLE_SECONDS,
    ) -> None:
        self.name = name
        self._command = command
        self._env = dict(env) if env is not None else None
        self._cwd = cwd
        self._quit_input = quit_input
        self._on_line = on_line
        self._on_restart = on_restart
        self._backoff = tuple(backoff)
        self._stable_seconds = stable_seconds
        self._log = logging.getLogger(f"cctvai.{name}")
        self._stop = threading.Event()
        self._started = threading.Event()
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._started_at = 0.0
        self._thread: threading.Thread | None = None
        self.restarts = 0
        self.last_exit_code: int | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    @property
    def uptime(self) -> float:
        """Berapa detik proses yang sekarang sudah berjalan (0 bila sedang tidak berjalan)."""
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                return 0.0
            return time.monotonic() - self._started_at

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError(f"{self.name} sudah dijalankan")
        self._thread = threading.Thread(target=self._supervise, name=f"proc-{self.name}", daemon=True)
        self._thread.start()

    def wait_running(self, timeout: float) -> bool:
        """Tunggu sampai proses pertama kali berhasil dinyalakan."""
        return self._started.wait(timeout)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        with self._lock:
            process = self._process
        if process is not None and process.poll() is None:
            self._shutdown(process, timeout)
        if self._thread is not None:
            self._thread.join(timeout + 15)

    def _spawn(self) -> subprocess.Popen:
        command = self._command() if callable(self._command) else self._command
        # Di Windows proses anak diberi grup sendiri supaya Ctrl+C di jendela tidak mematikannya mendadak;
        # kita yang menghentikannya dengan rapi lewat stop().
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        return subprocess.Popen(
            [str(part) for part in command],
            stdin=subprocess.PIPE if self._quit_input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=self._env,
            cwd=str(self._cwd) if self._cwd else None,
            creationflags=flags,
            start_new_session=os.name != "nt",
        )

    def _pump(self, process: subprocess.Popen) -> None:
        assert process.stdout is not None
        for raw in iter(process.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            self._log.debug("%s", line)
            if self._on_line is not None:
                try:
                    self._on_line(line)
                except Exception:
                    self._log.exception("Penangan baris untuk %s gagal", self.name)
        process.stdout.close()

    def _shutdown(self, process: subprocess.Popen, timeout: float) -> None:
        if self._quit_input is not None and process.stdin is not None:
            try:
                process.stdin.write(self._quit_input)
                process.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                process.wait(timeout)
                return
            except subprocess.TimeoutExpired:
                self._log.warning("%s tidak berhenti dengan rapi, dihentikan paksa", self.name)
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)

    def _supervise(self) -> None:
        failures = 0
        while not self._stop.is_set():
            started_at = time.monotonic()
            exit_code: int | None = None
            try:
                process = self._spawn()
            except (KitError, OSError) as exc:
                reason = f"belum bisa dijalankan ({exc})"
            else:
                with self._lock:
                    self._process = process
                    self._started_at = started_at
                self._started.set()
                if self._stop.is_set():
                    self._shutdown(process, 5.0)
                self._pump(process)
                exit_code = process.wait()
                self.last_exit_code = exit_code
                reason = f"berhenti (kode {exit_code})"
            if self._stop.is_set():
                break
            if exit_code is not None and time.monotonic() - started_at >= self._stable_seconds:
                failures = 0
            delay = next_delay(failures, self._backoff)
            failures += 1
            self.restarts += 1
            self._log.warning("%s %s, dicoba lagi dalam %s detik", self.name, reason, delay)
            if self._on_restart is not None:
                try:
                    self._on_restart(exit_code, delay)
                except Exception:
                    self._log.exception("Penangan nyala ulang untuk %s gagal", self.name)
            self._stop.wait(delay)


def shut_down(*steps: Callable[[], object] | None) -> None:
    """Jalankan semua langkah penutupan berurutan sampai habis; langkah None dilewati.

    Galat di satu langkah dicatat lalu langkah berikutnya tetap jalan, dan Ctrl+C yang ditekan lagi selama
    penutupan hanya dijawab pesan. Tanpa ini MediaMTX dan FFmpeg bisa tertinggal memegang port.
    """
    guarded = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, _still_closing) if guarded else None
    try:
        for step in steps:
            if step is None:
                continue
            try:
                step()
            except Exception as exc:  # langkah sesudahnya tetap harus jalan
                reason = redact(str(exc)) or type(exc).__name__
                LOG.warning("Satu bagian gagal ditutup (%s). Bagian lain tetap ditutup.", reason)
    finally:
        if guarded:
            signal.signal(signal.SIGINT, previous if previous is not None else signal.default_int_handler)


def _still_closing(signum: int, frame: object) -> None:
    LOG.info("Sedang menutup, tunggu sebentar...")
