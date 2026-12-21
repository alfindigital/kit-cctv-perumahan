from __future__ import annotations

import base64
import io
import logging

import httpx
import pytest
from PIL import Image

from cctvai import narrator
from cctvai.config import AiConfig
from fake_ai import FakeAi

API_KEY = "kunci-" + "uji-" + "123"


def _jpeg(width: int = 1600, height: int = 900) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 40, 40)).save(out, format="JPEG")
    return out.getvalue()


def _ai(fake: FakeAi, key: str = API_KEY) -> AiConfig:
    return AiConfig(url=fake.base_url, model="model-uji", api_key=key)


@pytest.fixture
def fake_ai():
    servers: list[FakeAi] = []

    def make(**kwargs) -> FakeAi:
        server = FakeAi(**kwargs)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def test_endpoint_menambah_akhiran_dan_tidak_menggandakan():
    assert narrator.endpoint("https://api.contoh.id/v1") == "https://api.contoh.id/v1/chat/completions"
    assert narrator.endpoint("https://api.contoh.id/v1/") == "https://api.contoh.id/v1/chat/completions"
    assert narrator.endpoint("https://api.contoh.id/v1/chat/completions") == "https://api.contoh.id/v1/chat/completions"


def test_shrink_jpeg_mengecilkan_sisi_terpanjang_ke_640():
    small = Image.open(io.BytesIO(narrator.shrink_jpeg(_jpeg(1600, 900))))
    assert small.format == "JPEG"
    assert max(small.size) == 640
    tall = Image.open(io.BytesIO(narrator.shrink_jpeg(_jpeg(300, 1200))))
    assert max(tall.size) == 640


def test_shrink_jpeg_tidak_membesarkan_foto_kecil():
    small = Image.open(io.BytesIO(narrator.shrink_jpeg(_jpeg(320, 200))))
    assert small.size == (320, 200)


def test_payload_memuat_model_pesan_sistem_ringkasan_dan_foto_kecil():
    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji")
    payload = narrator.build_payload(ai, "Kejadian: orang 5.", [_jpeg()])
    assert payload["model"] == "model-uji"
    assert payload["max_tokens"] == 400
    system, user = payload["messages"]
    assert system == {"role": "system", "content": narrator.SYSTEM_PROMPT}
    assert user["role"] == "user"
    assert user["content"][0] == {"type": "text", "text": "Kejadian: orang 5."}
    url = user["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    image = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
    assert max(image.size) == 640


def test_payload_paling_banyak_empat_foto():
    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji")
    payload = narrator.build_payload(ai, "ringkasan", [_jpeg(400, 300)] * 6)
    images = [part for part in payload["messages"][1]["content"] if part["type"] == "image_url"]
    assert len(images) == 4


def test_foto_rusak_dilewati_dengan_peringatan(caplog):
    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji")
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        payload = narrator.build_payload(ai, "ringkasan", [b"bukan gambar", _jpeg(400, 300)])
    images = [part for part in payload["messages"][1]["content"] if part["type"] == "image_url"]
    assert len(images) == 1
    assert "dilewati" in caplog.text


def test_pesan_sistem_bahasa_indonesia_dan_berpagar():
    prompt = narrator.SYSTEM_PROMPT
    assert "3 sampai 5 kalimat" in prompt
    assert "identitas" in prompt
    assert "wajah" in prompt
    assert "mengarang angka" in prompt
    assert "tanpa daftar" in prompt
    assert prompt.isascii()


def test_narasi_dikirim_ke_alamat_chat_completions_dengan_bearer(fake_ai):
    fake = fake_ai(reply="Hari ini tenang.")
    result = narrator.narrate(_ai(fake), "Kejadian: orang 5.", [_jpeg()])
    assert result == "Hari ini tenang."
    request = fake.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["Authorization"] == "Bearer " + API_KEY
    assert request["body"]["model"] == "model-uji"
    assert request["body"]["messages"][1]["content"][0]["text"] == "Kejadian: orang 5."


def test_tanpa_kunci_tidak_ada_header_authorization(fake_ai):
    fake = fake_ai(reply="Aman.")
    assert narrator.narrate(_ai(fake, key=""), "ringkasan", []) == "Aman."
    headers = {name.lower() for name in fake.requests[0]["headers"]}
    assert "authorization" not in headers


def test_mati_tanpa_panggilan(fake_ai):
    fake = fake_ai()
    assert narrator.narrate(AiConfig(), "ringkasan", []) is None
    assert narrator.narrate(AiConfig(url=fake.base_url), "ringkasan", []) is None
    assert fake.requests == []


def test_jawaban_berbagian_digabung(fake_ai):
    fake = fake_ai(reply=[{"type": "text", "text": "Bagian satu."}, {"type": "text", "text": "Bagian dua."}])
    assert narrator.narrate(_ai(fake), "ringkasan", []) == "Bagian satu. Bagian dua."


@pytest.mark.parametrize("status", [500, 401])
def test_status_galat_menjadi_none_tanpa_kunci_di_peringatan(fake_ai, caplog, status):
    fake = fake_ai(status=status)
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(_ai(fake), "ringkasan", []) is None
    assert "Narasi AI gagal" in caplog.text
    assert "kalimat baku" in caplog.text
    assert API_KEY not in caplog.text


def test_json_rusak_menjadi_none(fake_ai, caplog):
    fake = fake_ai(raw=b"{bukan json")
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(_ai(fake), "ringkasan", []) is None
    assert "Narasi AI gagal" in caplog.text


def test_bentuk_jawaban_tak_dikenal_menjadi_none(fake_ai):
    fake = fake_ai(raw=b'{"choices": []}')
    assert narrator.narrate(_ai(fake), "ringkasan", []) is None


def test_waktu_habis_menjadi_none_tanpa_kunci_di_peringatan(fake_ai, caplog):
    fake = fake_ai(delay=2.0)
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(_ai(fake), "ringkasan", [], timeout=0.5) is None
    assert "waktu habis" in caplog.text
    assert API_KEY not in caplog.text


def test_sambungan_gagal_menjadi_none(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("tidak tersambung ke " + API_KEY, request=request)

    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji", api_key=API_KEY)
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(ai, "ringkasan", [], transport=httpx.MockTransport(handler)) is None
    assert "Narasi AI gagal" in caplog.text
    assert API_KEY not in caplog.text


def test_transport_tiruan_dipakai():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "Dari transport."}}]})

    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji")
    assert narrator.narrate(ai, "ringkasan", [], transport=httpx.MockTransport(handler)) == "Dari transport."


def test_hasil_diubah_ke_ascii_dan_spasi_dirapikan(fake_ai):
    fake = fake_ai(reply="Caf\u00e9 ramai \u2014 sekali.\n\n\n  Orang   lewat \u00fc \U0001F600 ya.")
    result = narrator.narrate(_ai(fake), "ringkasan", [])
    assert result == "Cafe ramai - sekali. Orang lewat u ya."
    assert result.isascii()


def test_tanda_pisah_menjadi_tanda_hubung_supaya_kata_dan_angka_tidak_menyatu(fake_ai):
    fake = fake_ai(reply="Toko sepi\u2014hanya 3 orang pukul 22.00\u201323.00 dan 05.00 \u2013 06.00.")
    result = narrator.narrate(_ai(fake), "ringkasan", [])
    assert result == "Toko sepi - hanya 3 orang pukul 22.00-23.00 dan 05.00 - 06.00."


def test_jawaban_kosong_atau_hanya_simbol_menjadi_none(fake_ai):
    assert narrator.narrate(_ai(fake_ai(reply="   \n ")), "ringkasan", []) is None
    assert narrator.narrate(_ai(fake_ai(reply="\U0001F600\U0001F600")), "ringkasan", []) is None


def test_teks_panjang_dipotong_di_akhir_kalimat_terdekat(fake_ai):
    sentence = "Ini kalimat uji yang cukup panjang. "
    fake = fake_ai(reply=sentence * 60)
    result = narrator.narrate(_ai(fake), "ringkasan", [])
    assert result is not None
    assert len(result) <= narrator.MAX_CHARS
    assert result.endswith("panjang.")
    assert len(result) > narrator.MAX_CHARS - len(sentence)


def test_teks_panjang_tanpa_tanda_akhir_dipotong_di_batas_kata(fake_ai):
    fake = fake_ai(reply="kata " * 400)
    result = narrator.narrate(_ai(fake), "ringkasan", [])
    assert result is not None
    assert len(result) <= narrator.MAX_CHARS
    assert result.endswith("kata")


def _hanya_satu_peringatan(caplog) -> None:
    peringatan = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == "cctvai.narrator"]
    assert len(peringatan) == 1


def test_alamat_port_rusak_menjadi_none_tanpa_galat(caplog):
    ai = AiConfig(url="http://127.0.0.1:99999" + "x/v1", model="model-uji")
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(ai, "ringkasan", []) is None
    _hanya_satu_peringatan(caplog)


def test_kunci_bukan_ascii_menjadi_none_tanpa_galat(caplog):
    kunci = "k\u00e9y" + "12345"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji", api_key=kunci)
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(ai, "ringkasan", [_jpeg()], transport=httpx.MockTransport(handler)) is None
    _hanya_satu_peringatan(caplog)
    assert kunci not in caplog.text


def test_foto_bom_dekompresi_menjadi_none_tanpa_galat(monkeypatch, caplog):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    ai = AiConfig(url="https://api.contoh.id/v1", model="model-uji")
    with caplog.at_level(logging.WARNING, logger="cctvai.narrator"):
        assert narrator.narrate(ai, "ringkasan", [_jpeg(1600, 900)]) is None
    _hanya_satu_peringatan(caplog)
