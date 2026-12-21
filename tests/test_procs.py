from __future__ import annotations

import sys
import time

from cctvai.errors import KitError
from cctvai.procs import BACKOFF_SECONDS, ManagedProcess, next_delay

PYTHON = sys.executable


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_urutan_jeda_coba_ulang():
    assert BACKOFF_SECONDS == (1, 2, 5, 10, 30)
    assert [next_delay(count) for count in range(7)] == [1, 2, 5, 10, 30, 30, 30]


def test_baris_keluaran_diteruskan_dan_proses_bisa_dihentikan():
    lines = []
    script = "import time; print('halo dari anak'); time.sleep(60)"
    process = ManagedProcess("uji", [PYTHON, "-u", "-c", script], on_line=lines.append)
    process.start()
    assert process.wait_running(10)
    assert wait_until(lambda: lines == ["halo dari anak"])
    assert process.running
    started = time.monotonic()
    process.stop()
    assert time.monotonic() - started < 10
    assert not process.running


def test_berhenti_rapi_lewat_masukan():
    script = "import sys; line = sys.stdin.readline(); sys.exit(0 if line.strip() == 'q' else 3)"
    process = ManagedProcess("uji", [PYTHON, "-c", script], quit_input=b"q\n")
    process.start()
    assert process.wait_running(10)
    process.stop()
    assert process.last_exit_code == 0


def test_proses_yang_mati_dinyalakan_lagi_dengan_jeda():
    events = []
    process = ManagedProcess(
        "uji",
        [PYTHON, "-c", "import sys; sys.exit(4)"],
        backoff=(0.05, 0.1),
        on_restart=lambda code, delay: events.append((code, delay)),
    )
    process.start()
    assert wait_until(lambda: len(events) >= 3)
    process.stop()
    assert events[:3] == [(4, 0.05), (4, 0.1), (4, 0.1)]
    assert process.restarts >= 3


def test_hitungan_gagal_kembali_nol_setelah_jalan_stabil():
    delays = []
    process = ManagedProcess(
        "uji",
        [PYTHON, "-c", "import sys, time; time.sleep(0.4); sys.exit(1)"],
        backoff=(0.01, 30.0),
        stable_seconds=0.2,
        on_restart=lambda code, delay: delays.append(delay),
    )
    process.start()
    assert wait_until(lambda: len(delays) >= 2, timeout=15)
    process.stop()
    assert delays[:2] == [0.01, 0.01]


def test_perintah_dari_fungsi_dan_galatnya_dianggap_gagal_mulai():
    attempts = []

    def command():
        attempts.append(1)
        if len(attempts) < 3:
            raise KitError("kamera belum siap")
        return [PYTHON, "-c", "import time; time.sleep(60)"]

    process = ManagedProcess("uji", command, backoff=(0.05,))
    process.start()
    assert process.wait_running(10)
    assert len(attempts) == 3
    process.stop()


def test_berhenti_saat_proses_sudah_mati_tidak_menimbulkan_galat():
    process = ManagedProcess("uji", [PYTHON, "-c", "pass"], quit_input=b"q\n", backoff=(30.0,))
    process.start()
    assert wait_until(lambda: process.restarts >= 1)
    process.stop()
    assert not process.running


def test_lama_jalan_dihitung_selama_proses_hidup():
    process = ManagedProcess("uji", [PYTHON, "-c", "import time; time.sleep(60)"])
    assert process.uptime == 0.0
    process.start()
    assert process.wait_running(10)
    time.sleep(0.5)
    assert process.uptime >= 0.3
    process.stop()
    assert process.uptime == 0.0


def test_program_tidak_ditemukan_tidak_menghentikan_pengawas():
    codes = []
    process = ManagedProcess(
        "uji", ["program-yang-tidak-ada-cctvai"], backoff=(0.05,), on_restart=lambda code, delay: codes.append(code)
    )
    process.start()
    assert wait_until(lambda: len(codes) >= 2)
    process.stop()
    assert codes[:2] == [None, None]
