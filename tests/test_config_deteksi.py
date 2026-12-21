from __future__ import annotations

from pathlib import Path

import pytest

from cctvai.config import ConfigError, DashboardConfig, DetectConfig, load_config, peek_model
from cctvai.redact import redact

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


def test_bawaan_deteksi_dan_dashboard_sesuai_rancangan(tmp_path):
    config = load_config(write(tmp_path, CAMERA), environ={})
    assert config.detect == DetectConfig(
        model="ringan",
        fps=2.0,
        threshold=0.5,
        classes=("orang", "mobil", "motor"),
        closed_hours=(21 * 60, 6 * 60),
        alarm_gap_seconds=120,
        custom_model=None,
        custom_classes=(),
    )
    assert config.dashboard == DashboardConfig(port=8080, lan=False, password="")


def test_berkas_contoh_memberi_nilai_yang_sama_dengan_bawaan():
    config = load_config(KIT / "contoh" / "pengaturan.contoh.ini", environ={})
    assert config.detect == DetectConfig()
    assert config.dashboard == DashboardConfig()


def test_isian_deteksi_dibaca(tmp_path):
    text = CAMERA + (
        "[deteksi]\nmodel = Akurat\nfps = 0,5\nambang = 0.35\nkelas = Orang, motor, orang\n"
        "jam_tutup = 22.30-05:15\njeda_alarm_detik = 60\n"
    )
    detect = load_config(write(tmp_path, text), environ={}).detect
    assert detect.model == "akurat"
    assert detect.fps == 0.5
    assert detect.threshold == 0.35
    assert detect.classes == ("orang", "motor")
    assert detect.closed_hours == (22 * 60 + 30, 5 * 60 + 15)
    assert detect.alarm_gap_seconds == 60


def test_jam_tutup_dikosongkan_berarti_tidak_ada_jam_tutup(tmp_path):
    detect = load_config(write(tmp_path, CAMERA + "[deteksi]\njam_tutup =\n"), environ={}).detect
    assert detect.closed_hours is None


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("model = besar", "model"),
        ("fps = 0", "fps"),
        ("fps = dua", "fps"),
        ("ambang = 50", "ambang"),
        ("kelas =", "kelas"),
        ("kelas = orang, kucing", "kelas"),
        ("jam_tutup = 21-06", "jam_tutup"),
        ("jam_tutup = 25:00-06:00", "jam_tutup"),
        ("jam_tutup = 21:00-21:00", "jam_tutup"),
        ("jeda_alarm_detik = 5", "jeda_alarm_detik"),
    ],
)
def test_isian_deteksi_yang_salah_ditolak_dengan_nama_kuncinya(tmp_path, line, key):
    problems = problems_of(write(tmp_path, CAMERA + "[deteksi]\n" + line + "\n"))
    assert len(problems) == 1
    assert problems[0].startswith(f"[deteksi] {key}:")


def test_hewan_tidak_bisa_dijadikan_kejadian(tmp_path):
    problems = problems_of(write(tmp_path, CAMERA + "[deteksi]\nkelas = orang, hewan\n"))
    assert "orang, mobil, motor" in problems[0]
    assert "tidak dijadikan kejadian" in problems[0]


def test_model_khusus_memakai_nama_kelasnya_sendiri(tmp_path):
    text = CAMERA + "[deteksi]\nmodel_khusus = model/helm.onnx\nkelas_khusus = helm, rompi_kerja\n"
    detect = load_config(write(tmp_path / "kit saya", text), environ={}).detect
    assert detect.custom_model == (tmp_path / "kit saya" / "model" / "helm.onnx").resolve()
    assert detect.custom_classes == ("helm", "rompi_kerja")
    assert detect.classes == ("helm", "rompi_kerja")


def test_kelas_boleh_sebagian_dari_kelas_khusus(tmp_path):
    text = CAMERA + "[deteksi]\nmodel_khusus = helm.onnx\nkelas_khusus = helm, rompi\nkelas = rompi\n"
    assert load_config(write(tmp_path, text), environ={}).detect.classes == ("rompi",)


def test_kelas_bawaan_ditolak_bila_model_khusus_tidak_mengenalnya(tmp_path):
    text = CAMERA + "[deteksi]\nmodel_khusus = helm.onnx\nkelas_khusus = helm, rompi\nkelas = orang\n"
    problems = problems_of(write(tmp_path, text))
    assert problems == ["[deteksi] kelas: tidak dikenal: orang. Pilihannya hanya: helm, rompi"]


@pytest.mark.parametrize(
    ("lines", "key"),
    [
        ("model_khusus = helm.onnx", "kelas_khusus"),
        ("kelas_khusus = helm", "kelas_khusus"),
        ("model_khusus = helm.pt\nkelas_khusus = helm", "model_khusus"),
        ("model_khusus = helm.onnx\nkelas_khusus = Helm Putih", "kelas_khusus"),
    ],
)
def test_model_khusus_yang_setengah_diisi_ditolak(tmp_path, lines, key):
    problems = problems_of(write(tmp_path, CAMERA + "[deteksi]\n" + lines + "\n"))
    assert len(problems) == 1
    assert problems[0].startswith(f"[deteksi] {key}:")


def test_isian_dashboard_dibaca_dan_kata_sandinya_disamarkan(tmp_path):
    text = CAMERA + "[dashboard]\nport = 9000\nbuka_ke_lan = ya\nkata_sandi = buka-pintu-42\n"
    dashboard = load_config(write(tmp_path, text), environ={}).dashboard
    assert dashboard == DashboardConfig(port=9000, lan=True, password="buka-pintu-42")
    assert "buka-pintu-42" not in redact("kata sandi dashboard: buka-pintu-42")


@pytest.mark.parametrize(
    ("lines", "key"),
    [
        ("buka_ke_lan = ya", "kata_sandi"),
        ("kata_sandi = pendek", "kata_sandi"),
        ("kata_sandi = ada spasi di sini", "kata_sandi"),
        ("port = 80", "port"),
        ("port = 6665", "port"),
        ("port = 6669", "port"),
        ("buka_ke_lan = mungkin", "buka_ke_lan"),
    ],
)
def test_isian_dashboard_yang_salah_ditolak(tmp_path, lines, key):
    problems = problems_of(write(tmp_path, CAMERA + "[dashboard]\n" + lines + "\n"))
    assert len(problems) == 1
    assert problems[0].startswith(f"[dashboard] {key}:")


def test_pesan_galat_tidak_mengulang_kata_sandi_dashboard(tmp_path):
    problems = problems_of(write(tmp_path, CAMERA + "[dashboard]\nkata_sandi = ada spasi di sini\n"))
    assert "ada spasi di sini" not in "\n".join(problems)


def test_kesalahan_deteksi_dan_dashboard_dilaporkan_sekaligus(tmp_path):
    text = CAMERA + "[deteksi]\nfps = 0\n[dashboard]\nport = 80\n"
    problems = problems_of(write(tmp_path, text))
    assert [problem.split(":")[0] for problem in problems] == ["[deteksi] fps", "[dashboard] port"]


def test_intip_model_untuk_perintah_pasang(tmp_path):
    assert peek_model(tmp_path / "tidak-ada.ini") == "ringan"
    assert peek_model(write(tmp_path / "a", "[deteksi]\nmodel = Akurat\n")) == "akurat"
    assert peek_model(write(tmp_path / "b", "[deteksi]\nmodel = besar\n")) == "ringan"
    assert peek_model(write(tmp_path / "c", "ini bukan berkas pengaturan\n")) == "ringan"
