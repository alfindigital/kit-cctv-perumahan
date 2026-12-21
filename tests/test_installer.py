from __future__ import annotations

import hashlib
import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cctvai import installer
from cctvai.errors import KitError
from cctvai.installer import Download, install_mediamtx, install_model
from cctvai.models import model_path
from cctvai.tools import MEDIAMTX_VERSION, mediamtx_path, tools_dir


def make_zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def served():
    payload: dict[str, bytes] = {}
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            data = payload.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield payload, hits, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def offer(served, members: dict[str, bytes]) -> Download:
    payload, _, base = served
    data = make_zip(members)
    payload["/mediamtx.zip"] = data
    return Download(url=base + "/mediamtx.zip", sha256=hashlib.sha256(data).hexdigest())


def test_unduh_cocokkan_lalu_pasang(served, tmp_path):
    exe_name = mediamtx_path(tmp_path).name
    download = offer(served, {exe_name: b"program", "LICENSE": b"MIT", "mediamtx.yml": b"contoh"})
    target = install_mediamtx(tmp_path, download)
    assert target == mediamtx_path(tmp_path)
    assert target.read_bytes() == b"program"
    assert (target.parent / "LICENSE").read_bytes() == b"MIT"
    assert not (target.parent / "mediamtx.yml").exists()
    assert (target.parent / "VERSI").read_text(encoding="utf-8").strip() == MEDIAMTX_VERSION
    assert not (tools_dir(tmp_path) / "unduhan" / "mediamtx.zip").exists()


def test_pemasangan_kedua_tidak_mengunduh_lagi(served, tmp_path):
    _, hits, _ = served
    download = offer(served, {mediamtx_path(tmp_path).name: b"program"})
    install_mediamtx(tmp_path, download)
    install_mediamtx(tmp_path, download)
    assert hits == ["/mediamtx.zip"]


def test_sidik_jari_tidak_cocok_dibatalkan(served, tmp_path):
    download = offer(served, {mediamtx_path(tmp_path).name: b"program"})
    with pytest.raises(KitError) as caught:
        install_mediamtx(tmp_path, Download(url=download.url, sha256="0" * 64))
    assert "sidik jari" in str(caught.value)
    assert not mediamtx_path(tmp_path).exists()
    assert not (tools_dir(tmp_path) / "unduhan" / "mediamtx.zip").exists()


def test_isi_arsip_di_luar_folder_tidak_ditulis(served, tmp_path):
    exe_name = mediamtx_path(tmp_path).name
    download = offer(served, {exe_name: b"program", "../../jahat.txt": b"x", "/jahat2.txt": b"x"})
    target = install_mediamtx(tmp_path / "data", download)
    assert sorted(path.name for path in target.parent.iterdir()) == sorted([exe_name, "VERSI"])
    assert not list(tmp_path.rglob("jahat*"))


def test_arsip_tanpa_program_ditolak(served, tmp_path):
    download = offer(served, {"LICENSE": b"MIT"})
    with pytest.raises(KitError) as caught:
        install_mediamtx(tmp_path, download)
    assert "tidak seperti yang diharapkan" in str(caught.value)
    assert not mediamtx_path(tmp_path).exists()


def test_unduhan_gagal_memberi_langkah_berikutnya(served, tmp_path):
    _, _, base = served
    with pytest.raises(KitError) as caught:
        install_mediamtx(tmp_path, Download(url=base + "/tidak-ada.zip", sha256="0" * 64))
    assert "python -m cctvai pasang" in str(caught.value)


def test_sumber_resmi_terkunci_pada_versi_dan_sidik_jari():
    assert MEDIAMTX_VERSION == "1.22.1"
    assert installer.WINDOWS_AMD64.url == (
        "https://github.com/bluenviron/mediamtx/releases/download/v1.22.1/mediamtx_v1.22.1_windows_amd64.zip"
    )
    assert installer.WINDOWS_AMD64.sha256 == "6e089bab90e6bc95ac1493665935c27c6f0c317df085785f14ed704c366b80a2"


def offer_model(served, data: bytes = b"isi model tiruan") -> Download:
    payload, _, base = served
    payload["/yolox_tiny.onnx"] = data
    return Download(url=base + "/yolox_tiny.onnx", sha256=hashlib.sha256(data).hexdigest())


def test_model_diunduh_dicocokkan_lalu_disimpan(served, tmp_path):
    target = install_model(tmp_path, "ringan", offer_model(served))
    assert target == model_path(tmp_path, "ringan")
    assert target.read_bytes() == b"isi model tiruan"
    assert not list((tools_dir(tmp_path) / "unduhan").iterdir())


def test_model_yang_sudah_cocok_tidak_diunduh_lagi(served, tmp_path):
    _, hits, _ = served
    download = offer_model(served)
    install_model(tmp_path, "ringan", download)
    install_model(tmp_path, "ringan", download)
    assert hits == ["/yolox_tiny.onnx"]


def test_model_yang_rusak_diunduh_ulang(served, tmp_path):
    _, hits, _ = served
    download = offer_model(served)
    target = install_model(tmp_path, "ringan", download)
    target.write_bytes(b"terpotong")
    install_model(tmp_path, "ringan", download)
    assert target.read_bytes() == b"isi model tiruan"
    assert len(hits) == 2


def test_model_dengan_sidik_jari_berbeda_dibatalkan(served, tmp_path):
    download = Download(url=offer_model(served).url, sha256="0" * 64)
    with pytest.raises(KitError) as caught:
        install_model(tmp_path, "ringan", download)
    assert "sidik jari" in str(caught.value) and "model deteksi" in str(caught.value)
    assert not model_path(tmp_path, "ringan").exists()
    assert not list((tools_dir(tmp_path) / "unduhan").iterdir())


def test_unduhan_model_gagal_memberi_langkah_berikutnya(served, tmp_path):
    _, _, base = served
    with pytest.raises(KitError) as caught:
        install_model(tmp_path, "ringan", Download(url=base + "/tidak-ada.onnx", sha256="0" * 64))
    assert "python -m cctvai pasang" in str(caught.value)


def test_nama_model_tidak_dikenal_ditolak(tmp_path):
    with pytest.raises(KitError) as caught:
        install_model(tmp_path, "raksasa")
    assert "akurat, ringan" in str(caught.value)
