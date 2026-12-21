from __future__ import annotations

from cctvai import models


def test_model_bawaan_terkunci_pada_sumber_resmi_dan_sidik_jarinya():
    base = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/"
    light, accurate = models.MODELS["ringan"], models.MODELS["akurat"]
    assert (light.file_name, light.url) == ("yolox_tiny.onnx", base + "yolox_tiny.onnx")
    assert light.sha256 == "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"
    assert (accurate.file_name, accurate.url) == ("yolox_s.onnx", base + "yolox_s.onnx")
    assert accurate.sha256 == "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
    assert sorted(models.MODELS) == ["akurat", "ringan"]


def test_model_disimpan_di_folder_data(tmp_path):
    assert models.model_path(tmp_path, "ringan") == tmp_path / "model" / "yolox_tiny.onnx"
    assert models.model_path(tmp_path, "akurat") == tmp_path / "model" / "yolox_s.onnx"


def test_kelas_bawaan_dipetakan_ke_nama_kit():
    assert len(models.COCO_NAMES) == 80
    groups = dict(models.builtin_groups())
    assert groups["orang"] == (0,)
    assert groups["mobil"] == (2, 5, 7)
    assert groups["motor"] == (3,)
    assert groups["hewan"] == tuple(range(14, 24))
    assert list(groups) == ["orang", "mobil", "motor", "hewan"]
    assert [models.COCO_NAMES[index] for index in groups["mobil"]] == ["car", "bus", "truck"]


def test_kelas_model_khusus_satu_nama_satu_nomor():
    assert models.custom_groups(("helm", "rompi")) == (("helm", (0,)), ("rompi", (1,)))
