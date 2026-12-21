from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from cctvai import cli, dashboard
from helpers import fake_token

KIT = Path(__file__).resolve().parents[1]

SETTINGS = """[telegram]
token = {token}

[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://127.0.0.1:9554/utama

[dashboard]
port = 8090
"""


def test_dashboard_meneruskan_pengaturan_dan_durasi(monkeypatch, tmp_path, capsys):
    seen = {}

    def run_dashboard(config, stop, duration=None):
        seen.update(
            cameras=[camera.key for camera in config.cameras],
            port=config.dashboard.port,
            duration=duration,
            stop=stop.is_set(),
        )

    monkeypatch.setattr(dashboard, "run_dashboard", run_dashboard)
    path = tmp_path / "pengaturan.ini"
    path.write_text(SETTINGS.format(token=fake_token()), encoding="utf-8")
    assert cli.main(["dashboard", "--pengaturan", str(path), "--durasi", "30"]) == 0
    assert seen == {"cameras": ["depan"], "port": 8090, "duration": 30.0, "stop": False}
    out = capsys.readouterr().out
    assert "Dashboard ditutup." in out
    assert out.isascii()


def test_dashboard_tanpa_berkas_pengaturan_menjelaskan_galatnya(tmp_path, capsys):
    assert cli.main(["dashboard", "--pengaturan", str(tmp_path / "tidak-ada.ini")]) == 2
    assert capsys.readouterr().err.startswith("Galat: ")


def test_daftar_perintah_tidak_memuat_pustaka_web():
    # Perintah lain (rekam, cek) harus tetap jalan walau pustaka dashboard belum terpasang atau rusak.
    code = (
        "import sys\n"
        "from cctvai import cli\n"
        "cli.build_parser()\n"
        "print(sorted(name for name in ('fastapi', 'uvicorn', 'starlette') if name in sys.modules))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=KIT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
