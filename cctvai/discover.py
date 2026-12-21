"""Mencari kamera ONVIF di jaringan lokal lewat WS-Discovery: satu pesan siaran, lalu kamera yang mendengar menjawab."""
from __future__ import annotations

import ipaddress
import logging
import select
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Sequence
from urllib.parse import unquote

MULTICAST = ("239.255.255.250", 3702)
RESEND_AFTER = 1.0
SCOPE_PREFIX = "onvif://www.onvif.org/"
PROBE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
    'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
    'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
    "<e:Header><w:MessageID>uuid:{message_id}</w:MessageID>"
    "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
    "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>"
    "<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"
)
LOG = logging.getLogger("cctvai.discover")


@dataclass(frozen=True)
class FoundDevice:
    ip: str
    urls: tuple[str, ...]
    name: str
    hardware: str


def build_probe(message_id: str) -> bytes:
    return PROBE.format(message_id=message_id).encode("utf-8")


def local_addresses() -> list[str]:
    """Alamat IPv4 komputer ini di tiap jaringan (kabel, Wi-Fi, VPN). Pesan pencarian dikirim lewat semuanya."""
    found: list[str] = []
    try:
        found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        try:
            # Tidak ada paket yang dikirim; ini hanya menanyakan alamat mana yang dipakai untuk keluar.
            route.connect(("192.0.2.1", 9))
            found.append(route.getsockname()[0])
        except OSError:
            pass
    unique: list[str] = []
    for address in found:
        if address not in unique and not address.startswith("127."):
            unique.append(address)
    return unique


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first_text(node: ET.Element, name: str) -> str:
    found = next((item for item in node.iter() if _local(item.tag) == name), None)
    return (found.text or "").strip() if found is not None else ""


def _scope(scopes: Sequence[str], kind: str) -> str:
    prefix = f"{SCOPE_PREFIX}{kind}/"
    for scope in scopes:
        if scope.lower().startswith(prefix):
            return unquote(scope[len(prefix):]).strip()
    return ""


def parse_matches(data: bytes) -> list[tuple[tuple[str, ...], str, str]]:
    """Baca jawaban pencarian menjadi (alamat ONVIF, nama, tipe). Jawaban yang bukan dari kamera menghasilkan daftar kosong."""
    # Jawaban datang dari perangkat mana pun di jaringan, jadi XML yang membawa definisi sendiri ditolak.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return []
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError):
        return []
    matches = []
    for node in root.iter():
        if _local(node.tag) != "ProbeMatch":
            continue
        addresses = _first_text(node, "XAddrs").split()
        urls = tuple(url for url in addresses if url.lower().startswith(("http://", "https://")))
        scopes = _first_text(node, "Scopes").split()
        matches.append((urls, _scope(scopes, "name"), _scope(scopes, "hardware")))
    return matches


def _merge(found: dict[str, FoundDevice], ip: str, urls: tuple[str, ...], name: str, hardware: str) -> None:
    old = found.get(ip)
    if old is None:
        found[ip] = FoundDevice(ip, urls, name, hardware)
        return
    merged = old.urls + tuple(url for url in urls if url not in old.urls)
    found[ip] = FoundDevice(ip, merged, old.name or name, old.hardware or hardware)


def _open(address: str) -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.bind((address, 0))
        if address != "0.0.0.0":
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
    except OSError as exc:
        LOG.debug("Jaringan %s tidak bisa dipakai untuk mencari kamera: %s", address, exc)
        sock.close()
        return None
    return sock


def _send(sockets: Sequence[socket.socket], message: bytes, targets: Sequence[tuple[str, int]]) -> None:
    for sock in sockets:
        for target in targets:
            try:
                sock.sendto(message, target)
            except OSError as exc:
                LOG.debug("Pesan pencarian tidak terkirim ke %s: %s", target[0], exc)


def discover(
    timeout: float = 3.0,
    targets: Sequence[tuple[str, int]] | None = None,
    bind_addresses: Sequence[str] | None = None,
) -> list[FoundDevice]:
    """Kirim pesan pencarian lalu kumpulkan kamera yang menjawab selama `timeout` detik, urut menurut alamat IP."""
    targets = list(targets) if targets else [MULTICAST]
    addresses = list(bind_addresses) if bind_addresses is not None else local_addresses()
    # Komputer bisa punya beberapa jaringan sekaligus (Wi-Fi, kabel, VPN), jadi pesan dikirim dari tiap alamatnya.
    sockets = [sock for sock in (_open(address) for address in addresses or ["0.0.0.0"]) if sock is not None]
    message = build_probe(str(uuid.uuid4()))
    found: dict[str, FoundDevice] = {}
    try:
        _send(sockets, message, targets)
        started = time.monotonic()
        resend_at: float | None = started + RESEND_AFTER
        while sockets:
            now = time.monotonic()
            remaining = started + timeout - now
            if remaining <= 0:
                break
            if resend_at is not None and now >= resend_at:
                # UDP tidak menjamin pesan sampai, jadi pesan yang sama dikirim sekali lagi.
                _send(sockets, message, targets)
                resend_at = None
            ready, _, _ = select.select(sockets, [], [], min(remaining, 0.25))
            for sock in ready:
                try:
                    data, sender = sock.recvfrom(65535)
                except OSError:
                    # Di Windows, port tujuan yang tertutup membuat recvfrom menaikkan galat. Itu bukan jawaban kamera.
                    continue
                for urls, name, hardware in parse_matches(data):
                    _merge(found, sender[0], urls, name, hardware)
    finally:
        for sock in sockets:
            sock.close()
    return sorted(found.values(), key=lambda device: ipaddress.ip_address(device.ip))
