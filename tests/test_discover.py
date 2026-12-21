from __future__ import annotations

import socket
import threading
import time
import xml.etree.ElementTree as ET

import pytest

from cctvai.discover import FoundDevice, build_probe, discover, local_addresses, parse_matches

ONVIF_URL = "http://192.168.1.50:8000/onvif/device_service"
MATCH = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
    'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
    "<SOAP-ENV:Header>"
    "<wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches</wsa:Action>"
    "</SOAP-ENV:Header><SOAP-ENV:Body><d:ProbeMatches><d:ProbeMatch>"
    "<wsa:EndpointReference><wsa:Address>urn:uuid:a1b2c3</wsa:Address></wsa:EndpointReference>"
    "<d:Types>dn:NetworkVideoTransmitter</d:Types>"
    "<d:Scopes>onvif://www.onvif.org/type/video_encoder onvif://www.onvif.org/hardware/{hardware} "
    "onvif://www.onvif.org/name/{name} onvif://www.onvif.org/location/</d:Scopes>"
    "<d:XAddrs>{urls}</d:XAddrs><d:MetadataVersion>1</d:MetadataVersion>"
    "</d:ProbeMatch></d:ProbeMatches></SOAP-ENV:Body></SOAP-ENV:Envelope>"
)


def reply(hardware: str = "IPC-T1", name: str = "Kamera%20Depan", urls: str = ONVIF_URL) -> bytes:
    return MATCH.format(hardware=hardware, name=name, urls=urls).encode("utf-8")


class Responder:
    """Perangkat tiruan: menunggu pesan pencarian di UDP lokal lalu menjawab dengan isi yang ditentukan tes."""

    def __init__(self, replies: list[bytes]) -> None:
        self.replies = replies
        self.requests: list[bytes] = []
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.settimeout(0.2)
        self._running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def target(self) -> tuple[str, int]:
        return ("127.0.0.1", self._socket.getsockname()[1])

    def _serve(self) -> None:
        while self._running:
            try:
                data, sender = self._socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            self.requests.append(data)
            for answer in self.replies:
                self._socket.sendto(answer, sender)

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        self._socket.close()


@pytest.fixture
def responder():
    made: list[Responder] = []

    def make(replies: list[bytes]) -> Responder:
        made.append(Responder(replies))
        return made[-1]

    yield make
    for item in made:
        item.close()


def find(target: tuple[str, int], timeout: float = 1.5) -> list[FoundDevice]:
    return discover(timeout=timeout, targets=[target], bind_addresses=["127.0.0.1"])


def test_pesan_pencarian_meminta_perangkat_video():
    message = build_probe("abc-123")
    text = message.decode("utf-8")
    assert ET.fromstring(message).tag.endswith("Envelope")
    assert "uuid:abc-123" in text
    assert "dn:NetworkVideoTransmitter" in text
    assert "http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe" in text


def test_kamera_yang_menjawab_ditemukan(responder):
    second = "http://[fe80::1]:8000/onvif/device_service"
    device = responder([reply(urls=f"{ONVIF_URL} {second}")])
    assert find(device.target) == [
        FoundDevice(ip="127.0.0.1", urls=(ONVIF_URL, second), name="Kamera Depan", hardware="IPC-T1")
    ]
    assert b"NetworkVideoTransmitter" in device.requests[0]


def test_jawaban_berulang_digabung_jadi_satu(responder):
    other = "http://192.168.1.50:8899/onvif/device_service"
    device = responder([reply(name=""), reply(urls=other), reply()])
    found = find(device.target)
    assert len(found) == 1
    assert found[0].urls == (ONVIF_URL, other)
    assert found[0].name == "Kamera Depan"


def test_jawaban_rusak_diabaikan(responder):
    hostile = b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'
    device = responder([b"bukan xml sama sekali", b"<a><b/></a>", hostile, reply()])
    assert [item.ip for item in find(device.target)] == ["127.0.0.1"]
    assert parse_matches(hostile) == []
    assert parse_matches(b"") == []


def test_jawaban_tanpa_nama_dan_alamat_tetap_terbaca():
    assert parse_matches(reply(hardware="", name="", urls="ftp://192.168.1.50/x")) == [((), "", "")]


def test_tanpa_jawaban_hasilnya_kosong_dan_tidak_macet():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as closed:
        closed.bind(("127.0.0.1", 0))
        target = closed.getsockname()
    started = time.monotonic()
    # Port tujuan sudah ditutup. Di Windows itu membuat soket pengirim menerima galat, yang harus dilewati saja.
    assert find(target, timeout=1.2) == []
    assert time.monotonic() - started < 5


def test_jaringan_yang_tidak_bisa_dipakai_dilewati(responder):
    device = responder([reply()])
    # 203.0.113.7 bukan alamat komputer ini, jadi soketnya gagal dibuka dan dilewati tanpa menghentikan pencarian.
    found = discover(timeout=1.5, targets=[device.target], bind_addresses=["203.0.113.7", "127.0.0.1"])
    assert len(found) == 1


def test_alamat_lokal_tanpa_loopback():
    for address in local_addresses():
        assert len(socket.inet_aton(address)) == 4
        assert not address.startswith("127.")


def test_jawaban_ber_doctype_ditolak_walau_berisi_kamera():
    # Jawaban yang membawa definisi sendiri ditolak utuh, walau isinya tampak seperti jawaban kamera yang sah.
    hostile = reply().replace(b"?>", b'?><!DOCTYPE a [<!ENTITY b "c">]>', 1)
    assert b"<d:ProbeMatch>" in hostile
    assert parse_matches(hostile) == []
