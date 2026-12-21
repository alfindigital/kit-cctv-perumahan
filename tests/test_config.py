from __future__ import annotations

from pathlib import Path

import pytest

from cctvai.config import ConfigError, load_config, parse_rtsp_url, peek_data_dir, with_credentials
from cctvai.errors import KitError
from cctvai.redact import redact
from helpers import fake_token

KIT = Path(__file__).resolve().parents[1]

FULL = """[umum]
folder_data = data

[telegram]
token = ${CCTVAI_TELEGRAM_TOKEN}
chat_pemilik = 111111111
chat_arsip = -1001234567890
chat_alarm = 111111111
chat_rekap = 111111111

[kamera.depan]
nama = Kamera Depan
rtsp_utama = rtsp://admin:KATASANDI@192.168.1.50:8554/Streaming/Channels/101
rtsp_kecil = rtsp://admin:KATASANDI@192.168.1.50:8554/Streaming/Channels/102
onvif = http://192.168.1.50:8000
onvif_pengguna = admin
onvif_sandi = KATASANDI
zona = 0,0,100,100

[rekam]
durasi_klip_detik = 60
mode_unggah = semua
simpan_lokal_jam = 24
sisa_disk_min_gb = 5
suara = tidak

[deteksi]
model = ringan
fps = 2
ambang = 0.5
kelas = orang, mobil, motor
jam_tutup = 21:00-06:00
jeda_alarm_detik = 120
model_khusus =
kelas_khusus =

[rekap]
jam = 22:00
durasi_maks_detik = 60

[ai]
url =
model =
kunci_api =

[dashboard]
port = 8080
buka_ke_lan = tidak
kata_sandi =
"""

MINIMAL = """[kamera.depan]
rtsp_utama = rtsp://192.168.1.50:8554/a
"""


def write(folder: Path, text: str, name: str = "pengaturan.ini") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


def problems_of(path: Path, environ=None) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        load_config(path, environ=environ or {})
    return caught.value.problems


def test_contoh_lengkap_dari_rancangan_dimuat(tmp_path):
    token = fake_token()
    config = load_config(write(tmp_path, FULL), environ={"CCTVAI_TELEGRAM_TOKEN": token})
    assert config.data_dir == (tmp_path / "data").resolve()
    assert config.telegram.token == token
    assert config.telegram.chat_owner == 111111111
    assert config.telegram.chat_archive == -1001234567890
    assert config.archive_chat == -1001234567890
    camera = config.cameras[0]
    assert (camera.key, camera.name) == ("depan", "Kamera Depan")
    assert camera.rtsp_main.endswith("/Streaming/Channels/101")
    assert camera.rtsp_small.endswith("/Streaming/Channels/102")
    assert camera.onvif_url == "http://192.168.1.50:8000"
    assert camera.zone == (0.0, 0.0, 100.0, 100.0)
    assert config.record.clip_seconds == 60
    assert config.record.upload_mode == "semua"
    assert config.record.audio is False
    assert config.later["deteksi"]["kelas"] == "orang, mobil, motor"
    assert config.later["dashboard"]["port"] == "8080"


def test_berkas_contoh_bawaan_dimuat_tanpa_kamera():
    config = load_config(KIT / "contoh" / "pengaturan.contoh.ini", environ={})
    assert config.cameras == ()
    assert config.telegram.token == ""
    assert config.record.keep_local_hours == 24


def test_berkas_tidak_ada_memberi_langkah_berikutnya(tmp_path):
    with pytest.raises(KitError) as caught:
        load_config(tmp_path / "pengaturan.ini")
    assert "pengaturan.contoh.ini" in str(caught.value)


def test_variabel_lingkungan_yang_kosong_dilaporkan(tmp_path):
    problems = problems_of(write(tmp_path, FULL))
    assert any("CCTVAI_TELEGRAM_TOKEN" in problem and "[telegram] token" in problem for problem in problems)


def test_kunci_salah_ketik_diberi_saran(tmp_path):
    text = MINIMAL + "\n[telegram]\nchat_pemilk = 1\n"
    problems = problems_of(write(tmp_path, text))
    assert any("chat_pemilk" in problem and "chat_pemilik" in problem for problem in problems)


def test_bagian_tidak_dikenal_diberi_saran(tmp_path):
    problems = problems_of(write(tmp_path, MINIMAL + "\n[telegrm]\ntoken =\n"))
    assert any("[telegrm]" in problem and "telegram" in problem for problem in problems)


@pytest.mark.parametrize("section", ["kamera.depan_1", "kamera.depan-1", "kamera.1depan", "kamera." + "a" * 21, "kamera"])
def test_nama_kamera_harus_huruf_kecil_dan_angka(tmp_path, section):
    problems = problems_of(write(tmp_path, f"[{section}]\nrtsp_utama = rtsp://192.168.1.50:8554/a\n"))
    assert any("kamera" in problem for problem in problems)


def test_nama_bagian_huruf_besar_diterima(tmp_path):
    config = load_config(write(tmp_path, "[Kamera.Depan]\nrtsp_utama = rtsp://192.168.1.50:8554/a\n"), environ={})
    assert config.cameras[0].key == "depan"
    assert config.cameras[0].name == "Depan"


@pytest.mark.parametrize("password", ["p@ss", "p#ss", "p/ss", "p?ss"])
def test_sandi_karakter_khusus_ditolak_dengan_petunjuk(tmp_path, password):
    url = "rtsp://admin:" + password + "@192.168.1.50:8554/a"
    problems = problems_of(write(tmp_path, f"[kamera.depan]\nrtsp_utama = {url}\n"))
    assert len(problems) == 1
    assert "%40" in problems[0] and "--simpan" in problems[0]
    assert password not in problems[0]


def test_sandi_berisi_spasi_ditolak(tmp_path):
    url = "rtsp://admin:" + "p ss" + "@192.168.1.50:8554/a"
    problems = problems_of(write(tmp_path, f"[kamera.depan]\nrtsp_utama = {url}\n"))
    assert "%20" in problems[0]


def test_sandi_kode_persen_diterima_dan_disamarkan(tmp_path):
    text = "[kamera.depan]\nrtsp_utama = rtsp://admin:p%40ss%23w%261@192.168.1.50:8554/a\n"
    config = load_config(write(tmp_path, text), environ={})
    parts = parse_rtsp_url(config.cameras[0].rtsp_main)
    assert (parts.user, parts.password, parts.host, parts.port, parts.tail) == ("admin", "p@ss#w&1", "192.168.1.50", 8554, "/a")
    cleaned = redact("sandi p@ss#w&1 atau p%40ss%23w%261 tidak boleh tampil")
    assert "p@ss#w&1" not in cleaned and "p%40ss%23w%261" not in cleaned


def test_with_credentials_menulis_kode_persen():
    url = with_credentials("rtsp://192.168.1.50:8554/Streaming/Channels/101", "admin", "p@ss#w&1")
    assert url == "rtsp://admin:p%40ss%23w%261@192.168.1.50:8554/Streaming/Channels/101"
    assert parse_rtsp_url(url).password == "p@ss#w&1"
    assert with_credentials(url, None, None) == "rtsp://192.168.1.50:8554/Streaming/Channels/101"


@pytest.mark.parametrize("url", ["http://192.168.1.50/a", "192.168.1.50:8554/a", "rtsp://", "rtsp://192.168.1.50:99999/a"])
def test_alamat_rtsp_tidak_sah_ditolak(url):
    with pytest.raises(ValueError):
        parse_rtsp_url(url)


def test_berkas_berawalan_bom_dari_notepad_dimuat(tmp_path):
    path = tmp_path / "pengaturan.ini"
    path.write_bytes(b"\xef\xbb\xbf" + MINIMAL.encode("utf-8"))
    assert load_config(path, environ={}).cameras[0].key == "depan"


def test_berkas_bukan_utf8_diberi_petunjuk(tmp_path):
    path = tmp_path / "pengaturan.ini"
    path.write_bytes("[umum]\nfolder_data = donn\xe9es\n".encode("cp1252"))
    with pytest.raises(KitError) as caught:
        load_config(path, environ={})
    assert "UTF-8" in str(caught.value)


def test_kunci_ganda_dilaporkan_dengan_nomor_baris(tmp_path):
    problems = problems_of(write(tmp_path, "[rekam]\nsuara = ya\nsuara = tidak\n"))
    assert "baris 3" in problems[0] and "suara" in problems[0]


def test_isian_tanpa_judul_bagian_dilaporkan(tmp_path):
    problems = problems_of(write(tmp_path, "token = x\n[telegram]\n"))
    assert "judul bagian" in problems[0]


def test_baris_menjorok_dilaporkan(tmp_path):
    problems = problems_of(write(tmp_path, MINIMAL + "\n[rekam]\ndurasi_klip_detik = 60\n  mode_unggah = semua\n"))
    assert any("tepi kiri" in problem for problem in problems)


def test_chat_bukan_angka_dilaporkan(tmp_path):
    problems = problems_of(write(tmp_path, MINIMAL + "\n[telegram]\nchat_pemilik = @namasaya\n"))
    assert any("chat_pemilik" in problem and "telegram-id" in problem for problem in problems)


def test_token_salah_bentuk_tidak_ikut_tercetak(tmp_path):
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, MINIMAL + "\n[telegram]\ntoken = ini-bukan-token-12345\n"), environ={})
    assert "BotFather" in str(caught.value)
    assert "ini-bukan-token-12345" not in str(caught.value)


def test_batas_nilai_rekam(tmp_path):
    text = MINIMAL + "\n[rekam]\ndurasi_klip_detik = 5\nmode_unggah = acak\nsuara = mungkin\nsisa_disk_min_gb = 0,1\n"
    problems = problems_of(write(tmp_path, text))
    joined = "\n".join(problems)
    for key in ("durasi_klip_detik", "mode_unggah", "suara", "sisa_disk_min_gb"):
        assert f"[rekam] {key}" in joined


def test_angka_desimal_berkoma_diterima(tmp_path):
    config = load_config(write(tmp_path, MINIMAL + "\n[rekam]\nsisa_disk_min_gb = 2,5\n"), environ={})
    assert config.record.min_free_gb == 2.5


@pytest.mark.parametrize("zone", ["0,0,100", "a,b,c,d", "50,0,40,100", "0,0,100,120"])
def test_zona_salah_dilaporkan(tmp_path, zone):
    problems = problems_of(write(tmp_path, MINIMAL + f"zona = {zone}\n"))
    assert "[kamera.depan] zona" in problems[0]


def test_semua_masalah_dilaporkan_sekaligus(tmp_path):
    text = "[kamera.depan]\n\n[telegram]\nchat_pemilik = abc\n\n[rekam]\nsuara = mungkin\n"
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, text), environ={})
    assert len(caught.value.problems) == 3
    assert "(3 hal)" in str(caught.value)


def test_folder_dengan_spasi_dan_aksen(tmp_path):
    folder = tmp_path / "Folder Saya \u00e9"
    config = load_config(write(folder, MINIMAL + "\n[umum]\nfolder_data = data rekaman\n"), environ={})
    assert config.data_dir == (folder / "data rekaman").resolve()
    assert peek_data_dir(folder / "pengaturan.ini") == (folder / "data rekaman").resolve()


def test_tanpa_kamera_atau_telegram_diberi_langkah_berikutnya(tmp_path):
    config = load_config(write(tmp_path, "[umum]\nfolder_data = data\n"), environ={})
    with pytest.raises(KitError) as no_camera:
        config.require_cameras()
    assert "python -m cctvai cek" in str(no_camera.value)
    with pytest.raises(KitError) as no_telegram:
        config.require_telegram()
    assert "token" in str(no_telegram.value) and "telegram-id" in str(no_telegram.value)


def test_chat_arsip_kosong_memakai_chat_pemilik(tmp_path):
    token = fake_token()
    text = MINIMAL + "\n[telegram]\ntoken = ${T}\nchat_pemilik = 42\n"
    config = load_config(write(tmp_path, text), environ={"T": token})
    assert config.archive_chat == 42
    config.require_telegram()


def test_peek_data_dir_tahan_berkas_rusak(tmp_path):
    assert peek_data_dir(tmp_path / "tidak-ada.ini") == (tmp_path / "data").resolve()
    broken = write(tmp_path, "ini bukan berkas pengaturan\n")
    assert peek_data_dir(broken) == (tmp_path / "data").resolve()
