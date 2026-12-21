from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

from cctvai import cli
from cctvai.errors import KitError

KIT = Path(__file__).resolve().parents[1]


def make_command(name, run):
    return types.SimpleNamespace(NAME=name, HELP=f"perintah {name}", add_arguments=lambda parser: None, run=run)


def test_versi_dicetak(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--versi"])
    assert stop.value.code == 0
    assert capsys.readouterr().out.startswith("cctvai ")


def test_tanpa_perintah_menampilkan_bantuan(capsys):
    assert cli.main([]) == 1
    assert "perintah" in capsys.readouterr().out


def test_perintah_dijalankan_dan_kodenya_diteruskan(monkeypatch):
    monkeypatch.setattr(cli, "load_commands", lambda: [make_command("uji", lambda args: 7)])
    assert cli.main(["uji"]) == 7


def test_galat_pengguna_dicetak_singkat_dan_disamarkan(monkeypatch, capsys):
    def run(args):
        raise KitError("tidak bisa membuka rtsp://admin:rahasia@10.0.0.1/x")

    monkeypatch.setattr(cli, "load_commands", lambda: [make_command("uji", run)])
    assert cli.main(["uji"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Galat: ")
    assert "rahasia" not in err
    assert "Traceback" not in err


def test_setiap_modul_perintah_punya_antarmuka_lengkap():
    for module in cli.load_commands():
        assert isinstance(module.NAME, str) and module.NAME
        assert isinstance(module.HELP, str) and module.HELP
        assert callable(module.add_arguments) and callable(module.run)


@pytest.mark.parametrize("missing", ["httpx", "telegram"])
def test_pustaka_belum_terpasang_memberi_petunjuk_pasang(missing):
    # Pembeli yang lupa memasang pustaka harus mendapat petunjuk satu perintah, bukan puluhan baris jejak galat.
    code = f"import sys\nsys.modules[{missing!r}] = None\nfrom cctvai import cli\nsys.exit(cli.main(['--versi']))\n"
    result = subprocess.run([sys.executable, "-c", code], cwd=KIT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert missing in result.stderr
    assert "python -m pip install -r requirements.txt" in result.stderr
    assert "Traceback" not in result.stderr


def test_galat_impor_di_kode_kit_sendiri_tidak_disamarkan_jadi_petunjuk_pasang(monkeypatch):
    def broken():
        raise ModuleNotFoundError("No module named 'cctvai.commands.hilang'", name="cctvai.commands.hilang")

    monkeypatch.setattr(cli, "load_commands", broken)
    with pytest.raises(ModuleNotFoundError):
        cli.main(["--versi"])


def test_pustaka_yang_gagal_dimuat_saat_perintah_jalan_memberi_petunjuk(monkeypatch, capsys):
    # Pustaka berat (model deteksi, dashboard) baru dimuat saat perintahnya dijalankan.
    def run(args):
        raise ImportError("DLL load failed while importing onnxruntime_pybind11_state", name="onnxruntime.capi.x")

    monkeypatch.setattr(cli, "load_commands", lambda: [make_command("uji", run)])
    assert cli.main(["uji"]) == 2
    err = capsys.readouterr().err
    assert "onnxruntime" in err
    assert "python -m pip install -r requirements.txt" in err
    assert "Visual C++" in err
    assert "Traceback" not in err and err.isascii()


def test_petunjuk_visual_cpp_hanya_untuk_galat_dll(monkeypatch, capsys):
    def run(args):
        raise ModuleNotFoundError("No module named 'fastapi'", name="fastapi")

    monkeypatch.setattr(cli, "load_commands", lambda: [make_command("uji", run)])
    assert cli.main(["uji"]) == 2
    err = capsys.readouterr().err
    assert "fastapi" in err and "Visual C++" not in err


def test_galat_impor_kode_kit_saat_perintah_jalan_tidak_disamarkan(monkeypatch):
    def run(args):
        raise ModuleNotFoundError("No module named 'cctvai.hilang'", name="cctvai.hilang")

    monkeypatch.setattr(cli, "load_commands", lambda: [make_command("uji", run)])
    with pytest.raises(ModuleNotFoundError):
        cli.main(["uji"])
