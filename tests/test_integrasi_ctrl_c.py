"""Tes Ctrl+C di konsol sungguhan: perintah rekam harus menutup dengan rapi, mengirim klip terakhir, dan tidak
meninggalkan proses FFmpeg atau MediaMTX."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cctvai.hub import port_open
from fake_telegram import FakeTelegram
from helpers import CameraRig, fake_token

pytestmark = pytest.mark.integrasi

KIT = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().with_name("jalankan_rekam.py")
DATA_NAME = "data uji \u00e9"
PASSWORD = "p@ss#w&1"
OWNER = {"id": 111, "type": "private", "first_name": "Budi"}
DONE = re.compile(r"Selesai\. Catatan klip: terkirim (\d+), menunggu kirim 0, rusak 0\.")
# Program kecil yang menempel ke konsol proses lain lalu "menekan" Ctrl+C di sana, persis seperti tombol sungguhan:
# sinyalnya sampai ke semua proses di konsol itu, termasuk FFmpeg dan MediaMTX.
PRESS_CTRL_C = (
    "import ctypes, sys, time\n"
    "kernel = ctypes.windll.kernel32\n"
    "kernel.FreeConsole()\n"
    "if not kernel.AttachConsole(int(sys.argv[1])):\n"
    "    sys.exit(3)\n"
    "kernel.SetConsoleCtrlHandler(None, True)\n"
    "if not kernel.GenerateConsoleCtrlEvent(0, 0):\n"
    "    sys.exit(4)\n"
    "time.sleep(0.5)\n"
)


def powershell(script: str) -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=60
    )
    return result.stdout


def children_of(pid: int) -> dict[int, str]:
    """Proses anak langsung dari satu proses: nomor proses dan nama programnya."""
    script = (
        f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | "
        "ForEach-Object { '{0} {1}' -f $_.ProcessId, $_.Name }"
    )
    found: dict[int, str] = {}
    for line in powershell(script).splitlines():
        number, _, name = line.strip().partition(" ")
        if number.isdigit():
            found[int(number)] = name.lower()
    return found


def still_alive(pids) -> set[int]:
    if not pids:
        return set()
    listed = ",".join(str(pid) for pid in sorted(pids))
    out = powershell(f"Get-Process -Id {listed} -ErrorAction SilentlyContinue | ForEach-Object {{ $_.Id }}")
    return {int(word) for word in out.split() if word.isdigit()}


def wait_for(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.25)
    return bool(condition())


def test_ctrl_c_di_konsol_sungguhan(tools_ready, tmp_path):
    assert os.name == "nt", "Tes ini memeriksa perilaku konsol Windows."
    fake = FakeTelegram(fake_token(), [OWNER])
    rig = CameraRig(tmp_path / DATA_NAME, password=PASSWORD)
    settings = tmp_path / "pengaturan.ini"
    output = tmp_path / "keluaran.txt"
    process = None
    children: dict[int, str] = {}
    try:
        rig.start_camera()
        lines = [
            "[umum]",
            f"folder_data = {DATA_NAME}",
            "[telegram]",
            f"token = {fake_token()}",
            f"chat_pemilik = {OWNER['id']}",
            "[kamera.depan]",
            "nama = Kamera Depan",
            f"rtsp_utama = {rig.camera.rtsp_main}",
            "[rekam]",
            "durasi_klip_detik = 10",
        ]
        settings.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Konsol baru yang jendelanya disembunyikan: prosesnya punya konsol sungguhan, tetapi layar tidak terganggu.
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        hidden.wShowWindow = subprocess.SW_HIDE
        command = [sys.executable, str(DRIVER), fake.base_url, str(rig.hub_port), "rekam", "--pengaturan", str(settings)]
        with open(output, "wb") as sink:
            process = subprocess.Popen(
                command,
                cwd=str(KIT),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                startupinfo=hidden,
            )

        def shown() -> str:
            return output.read_text(encoding="utf-8", errors="replace")

        assert wait_for(lambda: len(fake.sent("sendVideo")) >= 1 or process.poll() is not None, 90), shown()
        assert process.poll() is None, shown()
        time.sleep(2)
        children = children_of(process.pid)
        assert {"mediamtx.exe", "ffmpeg.exe"} <= set(children.values()), children
        pressed = subprocess.run([sys.executable, "-c", PRESS_CTRL_C, str(process.pid)], timeout=30)
        assert pressed.returncode == 0
        code = process.wait(120)
        text = shown()
        assert code == 0, text
        assert "Menutup rekaman dengan rapi" in text
        # FFmpeg dan MediaMTX tidak ikut mati oleh Ctrl+C; mereka dihentikan program dengan rapi.
        assert "berhenti (kode" not in text, text
        videos = fake.sent("sendVideo")
        done = DONE.search(text)
        assert done is not None and int(done.group(1)) == len(videos) >= 2, text
        names = [video["files"]["video"]["filename"] for video in videos]
        assert names == sorted(set(names))
        assert all(video["files"]["video"]["size"] > 10_000 for video in videos)
        assert wait_for(lambda: not still_alive(children), 15), still_alive(children)
        assert not port_open(rig.hub_port)
        for secret in (PASSWORD, "p%40ss%23w%261", fake_token()):
            assert secret not in text
    finally:
        if process is not None and process.poll() is None:
            process.kill()
        # Bila tes gagal di tengah jalan, proses yang dinyalakan tes ini sendiri dihentikan supaya tidak tertinggal.
        leftovers = still_alive(children)
        if leftovers:
            powershell("Stop-Process -Force -Id " + ",".join(str(pid) for pid in sorted(leftovers)))
        rig.close()
        fake.close()
