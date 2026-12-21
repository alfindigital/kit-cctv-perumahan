from __future__ import annotations

from pathlib import Path

import pytest

import cctvai.config as cfg
from cctvai.config import ConfigError, load_config
from cctvai.errors import KitError

KIT = Path(__file__).resolve().parents[1]
CAMERA = "[kamera.depan]\nrtsp_utama = rtsp://192.168.1.50:8554/a\n"


def write(folder: Path, text: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "pengaturan.ini"
    path.write_text(text, encoding="utf-8")
    return path


def problems_of(path: Path) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        load_config(path, environ={})
    return caught.value.problems


def rekap(tmp_path, body: str):
    return load_config(write(tmp_path, CAMERA + "[rekap]\n" + body), environ={}).recap


def ai(tmp_path, body: str):
    return load_config(write(tmp_path, CAMERA + "[ai]\n" + body), environ={}).ai


def test_bawaan_rekap_22_00_dan_60_detik_dan_ai_mati(tmp_path):
    config = load_config(write(tmp_path, CAMERA), environ={})
    assert config.recap == cfg.RecapConfig(at_minutes=22 * 60, max_seconds=60)
    assert cfg.DEFAULT_RECAP_MINUTES == 22 * 60
    assert config.ai == cfg.AiConfig()
    assert config.ai.enabled is False


def test_jam_rekap_dengan_titik_diterima(tmp_path):
    assert rekap(tmp_path, "jam = 21.30\n").at_minutes == 21 * 60 + 30
    assert rekap(tmp_path / "b", "jam = 00:00\n").at_minutes == 0
    assert rekap(tmp_path / "c", "jam = 23:59\n").at_minutes == 23 * 60 + 59


@pytest.mark.parametrize("raw", ["25:00", "22", "jam sepuluh", "22:60", "7:5"])
def test_jam_rekap_salah_ditolak(tmp_path, raw):
    problems = problems_of(write(tmp_path, CAMERA + f"[rekap]\njam = {raw}\n"))
    assert len(problems) == 1
    assert problems[0].startswith("[rekap] jam:")
    assert "22:00" in problems[0]


@pytest.mark.parametrize("raw", ["5", "301", "abc"])
def test_durasi_rekap_di_luar_batas_ditolak(tmp_path, raw):
    problems = problems_of(write(tmp_path, CAMERA + f"[rekap]\ndurasi_maks_detik = {raw}\n"))
    assert problems[0].startswith("[rekap] durasi_maks_detik:")


def test_durasi_rekap_dibaca(tmp_path):
    assert rekap(tmp_path, "durasi_maks_detik = 120\n").max_seconds == 120
    assert rekap(tmp_path / "b", "durasi_maks_detik = 10\n").max_seconds == 10
    assert rekap(tmp_path / "c", "durasi_maks_detik = 300\n").max_seconds == 300


def test_ai_lengkap_https_hidup(tmp_path):
    key = "kunci-" + "uji-" + "123"
    settings = ai(tmp_path, f"url = https://api.contoh.id/v1\nmodel = gpt-kecil\nkunci_api = {key}\n")
    assert settings == cfg.AiConfig(url="https://api.contoh.id/v1", model="gpt-kecil", api_key=key)
    assert settings.enabled is True


def test_ai_tanpa_kunci_api_tetap_hidup(tmp_path):
    assert ai(tmp_path, "url = https://api.contoh.id/v1\nmodel = m\n").enabled is True


@pytest.mark.parametrize("host", ["127.0.0.1:11434", "localhost:11434", "[::1]:11434", "localhost"])
def test_ai_http_ke_komputer_sendiri_diterima(tmp_path, host):
    assert ai(tmp_path, f"url = http://{host}/v1\nmodel = m\n").enabled is True


@pytest.mark.parametrize("url", ["http://api.contoh.id/v1", "http://192.168.1.9:11434/v1", "ftp://x.id", "api.contoh.id"])
def test_ai_http_ke_alamat_lain_ditolak(tmp_path, url):
    problems = problems_of(write(tmp_path, CAMERA + f"[ai]\nurl = {url}\nmodel = m\n"))
    assert len(problems) == 1
    assert problems[0].startswith("[ai] url:")
    assert "https://" in problems[0]


def test_ai_url_tanpa_model_ditolak(tmp_path):
    problems = problems_of(write(tmp_path, CAMERA + "[ai]\nurl = https://api.contoh.id/v1\n"))
    assert len(problems) == 1
    assert problems[0].startswith("[ai] model:")


def test_ai_model_tanpa_url_ditolak(tmp_path):
    problems = problems_of(write(tmp_path, CAMERA + "[ai]\nmodel = m\n"))
    assert len(problems) == 1
    assert problems[0].startswith("[ai] url:")


def test_ai_kunci_tanpa_url_ditolak(tmp_path):
    key = "kunci-" + "uji-" + "123"
    problems = problems_of(write(tmp_path, CAMERA + f"[ai]\nkunci_api = {key}\n"))
    assert problems[0].startswith("[ai] url:")


def test_pesan_galat_tidak_memuat_kunci_api(tmp_path):
    key = "kunci-" + "uji-" + "987654"
    text = CAMERA + f"[ai]\nurl = http://api.contoh.id/v1\nkunci_api = {key}\n[rekap]\njam = salah\n"
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, text), environ={})
    assert len(caught.value.problems) == 2
    assert key not in str(caught.value)
    assert all(key not in problem for problem in caught.value.problems)


def test_semua_masalah_rekap_dan_ai_dilaporkan_sekali(tmp_path):
    problems = problems_of(write(tmp_path, CAMERA + "[rekap]\njam = x\ndurasi_maks_detik = 1\n[ai]\nmodel = m\n"))
    assert len(problems) == 3


def test_tujuan_alarm_dan_rekap_jatuh_ke_pemilik(tmp_path):
    text = CAMERA + "[telegram]\nchat_pemilik = 111\n"
    config = load_config(write(tmp_path, text), environ={})
    assert config.alarm_chat == 111
    assert config.recap_chat == 111


def test_tujuan_alarm_dan_rekap_sendiri_menang(tmp_path):
    text = CAMERA + "[telegram]\nchat_pemilik = 111\nchat_alarm = -222\nchat_rekap = -333\n"
    config = load_config(write(tmp_path, text), environ={})
    assert config.alarm_chat == -222
    assert config.recap_chat == -333


def test_tujuan_kosong_bila_pemilik_kosong(tmp_path):
    config = load_config(write(tmp_path, CAMERA), environ={})
    assert config.alarm_chat is None
    assert config.recap_chat is None


def test_require_owner_menolak_tanpa_chat_pemilik(tmp_path):
    config = load_config(write(tmp_path, CAMERA), environ={})
    with pytest.raises(KitError) as caught:
        config.require_owner()
    assert "chat_pemilik" in str(caught.value)
    assert "python -m cctvai telegram-id" in str(caught.value)


def test_require_owner_lolos_bila_terisi(tmp_path):
    config = load_config(write(tmp_path, CAMERA + "[telegram]\nchat_pemilik = 111\n"), environ={})
    assert config.require_owner() is None


def test_later_tetap_berisi_empat_bagian_mentah(tmp_path):
    config = load_config(write(tmp_path, CAMERA + "[rekap]\njam = 21.30\n"), environ={})
    assert set(config.later) == {"deteksi", "rekap", "ai", "dashboard"}
    assert config.later["rekap"]["jam"] == "21.30"


def test_berkas_contoh_rekap_dan_ai_terbaca_tanpa_masalah():
    config = load_config(KIT / "contoh" / "pengaturan.contoh.ini", environ={})
    assert config.recap == cfg.RecapConfig()
    assert config.ai == cfg.AiConfig()
    assert config.ai.enabled is False
