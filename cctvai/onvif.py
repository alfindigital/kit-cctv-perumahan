"""Klien ONVIF kecil: mengenali kamera, membaca profil siaran, dan tahu apakah kamera bisa digerakkan (PTZ)."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Sequence
from urllib.parse import urlsplit, urlunsplit
from xml.sax.saxutils import escape

import httpx

from .errors import KitError
from .redact import register_secret

DEVICE_PATH = "/onvif/device_service"
COMMON_PORTS = (8000, 80, 8080, 8899, 2020, 5000)
SOAP = "http://www.w3.org/2003/05/soap-envelope"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
DIGEST_TYPE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
BASE64_TYPE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"
TDS = "http://www.onvif.org/ver10/device/wsdl"
TRT = "http://www.onvif.org/ver10/media/wsdl"
TT = "http://www.onvif.org/ver10/schema"
TPTZ = "http://www.onvif.org/ver20/ptz/wsdl"

GET_TIME = f'<tds:GetSystemDateAndTime xmlns:tds="{TDS}"/>'
GET_INFO = f'<tds:GetDeviceInformation xmlns:tds="{TDS}"/>'
GET_CAPABILITIES = f'<tds:GetCapabilities xmlns:tds="{TDS}"><tds:Category>All</tds:Category></tds:GetCapabilities>'
GET_PROFILES = f'<trt:GetProfiles xmlns:trt="{TRT}"/>'
GET_STREAM_URI = (
    f'<trt:GetStreamUri xmlns:trt="{TRT}" xmlns:tt="{TT}"><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>'
    "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
    "<trt:ProfileToken>{token}</trt:ProfileToken></trt:GetStreamUri>"
)
GET_PRESETS = '<tptz:GetPresets xmlns:tptz="{tptz}"><tptz:ProfileToken>{profile}</tptz:ProfileToken></tptz:GetPresets>'
AUTH_MARKS = ("notauthorized", "not authorized", "failedauthentication", "unauthorized", "authentication fail")
AUTH_HINT = (
    "Kamera menolak nama pengguna atau kata sandi ONVIF. Di banyak kamera, akun ONVIF dibuat terpisah "
    "di aplikasi kamera dan berbeda dari akun aplikasinya."
)
DECLARED_ENCODING = re.compile(rb"""^\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._:-]+)["']""")
LOG = logging.getLogger("cctvai.onvif")


class OnvifError(KitError):
    """Galat ONVIF yang sudah digolongkan: auth, unreachable, unsupported, atau fault."""

    def __init__(self, kind: str, message: str, url: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.url = url


@dataclass(frozen=True)
class OnvifProfile:
    token: str
    name: str
    encoding: str | None
    width: int | None
    height: int | None
    has_ptz: bool
    stream_uri: str | None


@dataclass(frozen=True)
class PtzTarget:
    """Alamat layanan gerak kamera dan profil yang dipakai untuk menggerakkannya."""

    url: str
    profile: str


@dataclass(frozen=True)
class Preset:
    token: str
    name: str


@dataclass(frozen=True)
class OnvifReport:
    url: str
    manufacturer: str
    model: str
    firmware: str
    clock_offset_seconds: float
    has_ptz: bool
    profiles: tuple[OnvifProfile, ...]


def device_url(url: str) -> str:
    """Alamat tanpa jalur (seperti isi pengaturan.ini) dilengkapi dengan jalur ONVIF standar."""
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        return urlunsplit((parts.scheme, parts.netloc, DEVICE_PATH, parts.query, ""))
    return url


def _attr(value: str) -> str:
    """Escape untuk teks dan nilai atribut XML (tanda kutip ikut diamankan)."""
    return escape(value, {'"': "&quot;", "'": "&apos;"})


def password_digest(nonce: bytes, created: str, password: str) -> str:
    """Tanda tangan WS-Security: Base64(SHA1(nonce + waktu + kata sandi)). Kata sandi aslinya tidak ikut dikirim."""
    raw = nonce + created.encode("utf-8") + password.encode("utf-8")
    return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii")


def security_header(user: str, password: str, moment: datetime, nonce: bytes | None = None) -> str:
    nonce = os.urandom(16) if nonce is None else nonce
    created = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f'<wsse:Security xmlns:wsse="{WSSE}" xmlns:wsu="{WSU}" s:mustUnderstand="1"><wsse:UsernameToken>'
        f"<wsse:Username>{escape(user)}</wsse:Username>"
        f'<wsse:Password Type="{DIGEST_TYPE}">{password_digest(nonce, created, password)}</wsse:Password>'
        f'<wsse:Nonce EncodingType="{BASE64_TYPE}">{base64.b64encode(nonce).decode("ascii")}</wsse:Nonce>'
        f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>"
    )


def envelope(body: str, header: str = "") -> bytes:
    text = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{SOAP}"><s:Header>{header}</s:Header><s:Body>{body}</s:Body></s:Envelope>'
    )
    return text.encode("utf-8")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(node: ET.Element | None, *names: str) -> ET.Element | None:
    """Turun lewat nama anak tanpa memedulikan awalan ruang nama (tiap merek kamera memakai awalan berbeda)."""
    for name in names:
        if node is None:
            return None
        node = next((item for item in node if _local(item.tag) == name), None)
    return node


def _text(node: ET.Element | None, *names: str) -> str:
    found = _child(node, *names)
    return (found.text or "").strip() if found is not None else ""


def _parse_reply(content: bytes) -> ET.Element | None:
    """Baca jawaban kamera sebagai XML. Hasilnya None bila jawaban itu tidak bisa dibaca."""
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        return None
    except (ValueError, LookupError):
        # Pembaca XML bawaan Python menolak encoding multi-byte seperti gb2312, yang lazim pada kamera buatan
        # Tiongkok. Jawaban dijadikan teks dulu memakai encoding yang disebut kamera, baru dibaca.
        declared = DECLARED_ENCODING.match(content)
        if declared is None:
            return None
        try:
            return ET.fromstring(content.decode(declared.group(1).decode("ascii"), errors="replace"))
        except (ET.ParseError, ValueError, LookupError):
            return None


def _number(text: str) -> int | None:
    return int(text) if text.isdigit() else None


class OnvifClient:
    """Satu kamera ONVIF. Hanya membaca; tidak mengubah apa pun di kamera."""

    def __init__(self, url: str, user: str | None = None, password: str | None = None, timeout: float = 5.0) -> None:
        register_secret(password)
        self.url = url
        self._user = user
        self._password = password
        # trust_env=False: kamera ada di jaringan lokal, jadi pengaturan proxy komputer tidak boleh ikut dipakai.
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 2.0)),
            auth=httpx.DigestAuth(user, password) if user and password else None,
            trust_env=False,
        )
        self._offset: float | None = None

    def close(self) -> None:
        self._http.close()

    def _call(self, url: str, body: str, signed: bool = True) -> ET.Element:
        header = ""
        if signed and self._user and self._password:
            # Tanda tangan memakai jam kamera, bukan jam komputer ini.
            moment = datetime.now(timezone.utc) + timedelta(seconds=self.clock_offset())
            header = security_header(self._user, self._password, moment)
        try:
            reply = self._http.post(
                url, content=envelope(body, header), headers={"Content-Type": "application/soap+xml; charset=utf-8"}
            )
        except httpx.TimeoutException:
            raise OnvifError("unreachable", "Kamera tidak menjawab permintaan ONVIF (waktu tunggu habis).") from None
        except httpx.HTTPError as exc:
            raise OnvifError("unreachable", f"Alamat ONVIF tidak bisa dihubungi ({type(exc).__name__}).") from None
        return self._body_of(reply)

    def _body_of(self, reply: httpx.Response) -> ET.Element:
        if reply.status_code in (401, 403):
            raise OnvifError("auth", AUTH_HINT)
        root = _parse_reply(reply.content)
        body = _child(root, "Body") if root is not None and _local(root.tag) == "Envelope" else None
        if body is None:
            raise OnvifError(
                "unsupported", f"Alamat itu menjawab (HTTP {reply.status_code}), tetapi bukan dengan bahasa ONVIF."
            )
        fault = _child(body, "Fault")
        if fault is not None:
            text = " ".join(part.strip() for part in fault.itertext() if part.strip())
            if any(mark in text.lower() for mark in AUTH_MARKS):
                raise OnvifError("auth", AUTH_HINT)
            raise OnvifError("fault", f"Kamera menolak permintaan ONVIF: {text[:160]}")
        return body

    def clock_offset(self) -> float:
        """Selisih jam kamera terhadap jam komputer ini (detik). Dibaca sekali lalu diingat."""
        if self._offset is None:
            self._offset = self._read_clock_offset()
        return self._offset

    def _read_clock_offset(self) -> float:
        try:
            body = self._call(self.url, GET_TIME, signed=False)
        except OnvifError as exc:
            if exc.kind != "auth":
                raise
            # Sebagian kamera menutup pertanyaan jam dengan kata sandi. Anggap jamnya sama dengan jam komputer ini.
            return 0.0
        moment = next((node for node in body.iter() if _local(node.tag) == "UTCDateTime"), None)
        try:
            camera_now = datetime(
                int(_text(moment, "Date", "Year")),
                int(_text(moment, "Date", "Month")),
                int(_text(moment, "Date", "Day")),
                int(_text(moment, "Time", "Hour")),
                int(_text(moment, "Time", "Minute")),
                int(_text(moment, "Time", "Second")),
                tzinfo=timezone.utc,
            )
        except ValueError:
            LOG.debug("Jam kamera tidak terbaca; dianggap sama dengan jam komputer ini.")
            return 0.0
        return (camera_now - datetime.now(timezone.utc)).total_seconds()

    def _same_host(self, address: str) -> str:
        """Kamera sering melaporkan alamat layanan dengan IP atau port yang salah. Yang dipakai hanya jalurnya."""
        ours = urlsplit(self.url)
        return urlunsplit((ours.scheme, ours.netloc, urlsplit(address).path or ours.path, "", ""))

    def _device_information(self) -> tuple[str, str, str]:
        found = _child(self._call(self.url, GET_INFO), "GetDeviceInformationResponse")
        return _text(found, "Manufacturer"), _text(found, "Model"), _text(found, "FirmwareVersion")

    def _capabilities(self) -> tuple[str, str | None]:
        found = _child(self._call(self.url, GET_CAPABILITIES), "GetCapabilitiesResponse", "Capabilities")
        media = _text(found, "Media", "XAddr")
        ptz = _text(found, "PTZ", "XAddr")
        return (self._same_host(media) if media else self.url), (self._same_host(ptz) if ptz else None)

    def _profiles(self, media_url: str) -> list[OnvifProfile]:
        response = _child(self._call(media_url, GET_PROFILES), "GetProfilesResponse")
        items = [] if response is None else [item for item in response if _local(item.tag) == "Profiles"]
        found = []
        for item in items:
            token = item.get("token", "")
            if not token:
                continue
            video = _child(item, "VideoEncoderConfiguration")
            found.append(
                OnvifProfile(
                    token=token,
                    name=_text(item, "Name") or token,
                    encoding=_text(video, "Encoding") or None,
                    width=_number(_text(video, "Resolution", "Width")),
                    height=_number(_text(video, "Resolution", "Height")),
                    has_ptz=_child(item, "PTZConfiguration") is not None,
                    stream_uri=None,
                )
            )
        return found

    def _stream_uri(self, media_url: str, token: str) -> str | None:
        body = self._call(media_url, GET_STREAM_URI.format(token=escape(token)))
        return _text(body, "GetStreamUriResponse", "MediaUri", "Uri") or None

    def ptz_target(self) -> PtzTarget | None:
        """Layanan gerak kamera dan profilnya. None bila kamera tidak bisa digerakkan."""
        media_url, ptz_url = self._capabilities()
        if ptz_url is None:
            return None
        profile = next((item for item in self._profiles(media_url) if item.has_ptz), None)
        return None if profile is None else PtzTarget(url=ptz_url, profile=profile.token)

    def continuous_move(self, target: PtzTarget, pan: float, tilt: float, zoom: float) -> None:
        """Gerak terus sampai stop(). Elemen yang tidak dipakai tidak dikirim: kamera murah menolak Zoom yang tak didukung."""
        speed = ""
        if pan or tilt:
            speed += f'<tt:PanTilt x="{pan:g}" y="{tilt:g}"/>'
        if zoom:
            speed += f'<tt:Zoom x="{zoom:g}"/>'
        self._call(
            target.url,
            f'<tptz:ContinuousMove xmlns:tptz="{TPTZ}" xmlns:tt="{TT}">'
            f"<tptz:ProfileToken>{_attr(target.profile)}</tptz:ProfileToken>"
            f"<tptz:Velocity>{speed}</tptz:Velocity></tptz:ContinuousMove>",
        )

    def stop(self, target: PtzTarget) -> None:
        self._call(
            target.url,
            f'<tptz:Stop xmlns:tptz="{TPTZ}"><tptz:ProfileToken>{_attr(target.profile)}</tptz:ProfileToken>'
            "<tptz:PanTilt>true</tptz:PanTilt><tptz:Zoom>true</tptz:Zoom></tptz:Stop>",
        )

    def presets(self, target: PtzTarget) -> list[Preset]:
        body = self._call(target.url, GET_PRESETS.format(tptz=TPTZ, profile=_attr(target.profile)))
        response = _child(body, "GetPresetsResponse")
        found = []
        for item in [] if response is None else [node for node in response if _local(node.tag) == "Preset"]:
            token = item.get("token", "")
            if token:
                found.append(Preset(token=token, name=_text(item, "Name") or token))
        return found

    def goto_preset(self, target: PtzTarget, token: str) -> None:
        self._call(
            target.url,
            f'<tptz:GotoPreset xmlns:tptz="{TPTZ}"><tptz:ProfileToken>{_attr(target.profile)}</tptz:ProfileToken>'
            f"<tptz:PresetToken>{_attr(token)}</tptz:PresetToken></tptz:GotoPreset>",
        )

    def report(self) -> OnvifReport:
        """Baca semua yang perlu diketahui tentang kamera ini dalam satu laporan."""
        offset = self.clock_offset()
        manufacturer, model, firmware = self._device_information()
        media_url, ptz_url = self._capabilities()
        profiles = []
        for item in self._profiles(media_url):
            try:
                uri = self._stream_uri(media_url, item.token)
            except OnvifError as exc:
                if exc.kind != "fault":
                    raise
                LOG.debug("Profil %s tidak memberi alamat siaran: %s", item.token, exc)
                uri = None
            profiles.append(replace(item, stream_uri=uri))
        return OnvifReport(
            url=self.url,
            manufacturer=manufacturer,
            model=model,
            firmware=firmware,
            clock_offset_seconds=offset,
            has_ptz=ptz_url is not None or any(item.has_ptz for item in profiles),
            profiles=tuple(profiles),
        )


def find_onvif(
    ip: str,
    user: str | None = None,
    password: str | None = None,
    ports: Sequence[int] = COMMON_PORTS,
    timeout: float = 3.0,
) -> OnvifReport | None:
    """Coba port ONVIF yang umum satu per satu. Hasil None berarti tidak ada port yang menjawab dengan bahasa ONVIF.

    Bila port ONVIF ketemu tetapi akunnya ditolak, OnvifError jenis auth dinaikkan dengan url berisi alamat yang ketemu.
    """
    for port in ports:
        client = OnvifClient(f"http://{ip}:{port}{DEVICE_PATH}", user, password, timeout)
        try:
            client.clock_offset()
        except OnvifError as exc:
            LOG.debug("Port %s bukan ONVIF: %s", port, exc)
            continue
        else:
            try:
                return client.report()
            except OnvifError as exc:
                exc.url = client.url
                raise
        finally:
            client.close()
    return None
