"""Kamera ONVIF tiruan untuk tes: memeriksa tanda tangan WS-Security seperti kamera sungguhan."""
from __future__ import annotations

import base64
import hashlib
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE = "/onvif/device_service"
MEDIA = "/onvif/media_service"
PTZ = "/onvif/ptz_service"
PTZ_PROFILE = "utama"
PRESETS = (("1", "Pintu masuk"), ("2", "Kasir"))
# Awalan ruang nama sengaja berbeda dari yang dipakai klien, seperti kamera sungguhan yang beragam.
ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
    'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:ter="http://www.onvif.org/ver10/error">'
    "<SOAP-ENV:Body>{body}</SOAP-ENV:Body></SOAP-ENV:Envelope>"
)
FAULT = (
    "<SOAP-ENV:Fault><SOAP-ENV:Code><SOAP-ENV:Value>SOAP-ENV:Sender</SOAP-ENV:Value>"
    "<SOAP-ENV:Subcode><SOAP-ENV:Value>{code}</SOAP-ENV:Value></SOAP-ENV:Subcode></SOAP-ENV:Code>"
    '<SOAP-ENV:Reason><SOAP-ENV:Text xml:lang="en">{reason}</SOAP-ENV:Text></SOAP-ENV:Reason>'
    "</SOAP-ENV:Fault>"
)
PROFILE = (
    '<trt:Profiles token="{token}" fixed="true"><tt:Name>{name}</tt:Name>'
    '<tt:VideoEncoderConfiguration token="v-{token}"><tt:Name>v-{token}</tt:Name><tt:Encoding>H264</tt:Encoding>'
    "<tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>"
    "</tt:VideoEncoderConfiguration>{ptz}</trt:Profiles>"
)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


class FakeOnvif:
    """Server HTTP lokal yang menjawab permintaan ONVIF yang dipakai kit, termasuk gerak kamera (PTZ)."""

    def __init__(
        self,
        user: str = "admin",
        password: str = "rahasia",
        clock_offset: float = 0.0,
        ptz: bool = True,
        http_digest: bool = False,
        time_needs_auth: bool = False,
        not_onvif: bool = False,
        encoding: str = "UTF-8",
        manufacturer: str = "Tiruan",
        drop_move_reply: bool = False,
    ) -> None:
        self.user = user
        self.password = password
        self.clock_offset = clock_offset
        self.ptz = ptz
        self.http_digest = http_digest
        self.time_needs_auth = time_needs_auth
        self.not_onvif = not_onvif
        self.encoding = encoding
        self.manufacturer = manufacturer
        # Gerak dicatat dan dijalankan, tetapi sambungan diputus tanpa jawaban (jawaban hilang di jalan).
        self.drop_move_reply = drop_move_reply
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[str] = []
        # Catatan perintah PTZ yang diterima. Gerak: (profil, pan, tilt, zoom), None bila elemennya tidak dikirim.
        self.moves: list[tuple[str, float | None, float | None, float | None]] = []
        self.stops: list[str] = []
        # Preset yang dilaporkan (token, nama); token atau nama None berarti atributnya tidak dikirim.
        self.presets: list[tuple[str | None, str | None]] = list(PRESETS)
        self.gotos: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                status, text, extra = owner._answer(self.path, self.headers.get("Authorization", ""), body)
                if status == 0:
                    self.close_connection = True
                    return
                data = owner._encode(text)
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", f"application/soap+xml; charset={owner.encoding}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{DEVICE}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _encode(self, text: str) -> bytes:
        """Jawaban ditulis dengan encoding yang diminta tes; nama encoding yang tidak dikenal Python tetap dikirim apa adanya."""
        declared = text.replace('encoding="UTF-8"', f'encoding="{self.encoding}"', 1)
        try:
            return declared.encode(self.encoding)
        except LookupError:
            return declared.encode("utf-8")

    def now(self) -> datetime:
        """Jam menurut kamera tiruan ini (bisa sengaja dibuat berbeda dari jam komputer)."""
        return datetime.now(timezone.utc) + timedelta(seconds=self.clock_offset)

    def _answer(self, path: str, authorization: str, body: str) -> tuple[int, str, dict[str, str]]:
        with self._lock:
            self.bodies.append(body)
        if self.not_onvif:
            return 404, "<html><body>Not Found</body></html>", {}
        if self.http_digest and not self._http_digest_ok(authorization):
            challenge = 'Digest realm="onvif", nonce="4f2a9c7e1b", qop="auth", algorithm=MD5'
            return 401, "", {"WWW-Authenticate": challenge}
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return 400, "bukan xml", {}
        soap_body = next((child for child in root if local(child.tag) == "Body"), None)
        if soap_body is None or len(soap_body) == 0:
            return 400, "tanpa isi", {}
        request = soap_body[0]
        operation = local(request.tag)
        with self._lock:
            self.calls.append((path, operation))
        if operation == "GetSystemDateAndTime" and not self.time_needs_auth:
            return 200, ENVELOPE.format(body=self._time()), {}
        if not self._token_ok(root):
            fault = FAULT.format(code="ter:NotAuthorized", reason="Sender not authorized")
            return 400, ENVELOPE.format(body=fault), {}
        reply = self._reply(path, operation, request)
        if reply is None:
            fault = FAULT.format(code="ter:ActionNotSupported", reason="Action not supported")
            return 400, ENVELOPE.format(body=fault), {}
        status = 400 if reply.startswith("<SOAP-ENV:Fault>") else 200
        if status == 200 and operation == "ContinuousMove" and self.drop_move_reply:
            return 0, "", {}
        return status, ENVELOPE.format(body=reply), {}

    def _http_digest_ok(self, authorization: str) -> bool:
        if not authorization.startswith("Digest "):
            return False
        pairs = re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', authorization)
        fields = {key: quoted or bare for key, quoted, bare in pairs}
        first = md5(f"{self.user}:onvif:{self.password}")
        second = md5(f"POST:{fields.get('uri', '')}")
        expected = md5(f"{first}:{fields.get('nonce', '')}:{fields.get('nc', '')}:{fields.get('cnonce', '')}:auth:{second}")
        return fields.get("username") == self.user and fields.get("response") == expected

    def _token_ok(self, root: ET.Element) -> bool:
        wanted = ("Username", "Password", "Nonce", "Created")
        found = {local(node.tag): (node.text or "").strip() for node in root.iter() if local(node.tag) in wanted}
        if set(found) != set(wanted) or found["Username"] != self.user:
            return False
        try:
            created = datetime.strptime(found["Created"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            nonce = base64.b64decode(found["Nonce"])
        except ValueError:
            return False
        if abs((created - self.now()).total_seconds()) > 30:
            return False
        raw = nonce + found["Created"].encode("utf-8") + self.password.encode("utf-8")
        return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii") == found["Password"]

    def _time(self) -> str:
        now = self.now()
        return (
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime>"
            "<tt:DateTimeType>NTP</tt:DateTimeType><tt:DaylightSavings>false</tt:DaylightSavings><tt:UTCDateTime>"
            f"<tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute>"
            f"<tt:Second>{now.second}</tt:Second></tt:Time>"
            f"<tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>"
            "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
        )

    def _reply(self, path: str, operation: str, request: ET.Element) -> str | None:
        if path == DEVICE and operation == "GetDeviceInformation":
            return (
                f"<tds:GetDeviceInformationResponse><tds:Manufacturer>{self.manufacturer}</tds:Manufacturer>"
                "<tds:Model>T-100</tds:Model><tds:FirmwareVersion>1.2.3</tds:FirmwareVersion>"
                "<tds:SerialNumber>SN001</tds:SerialNumber><tds:HardwareId>H1</tds:HardwareId>"
                "</tds:GetDeviceInformationResponse>"
            )
        if path == DEVICE and operation == "GetCapabilities":
            # Alamat layanan sengaja memakai IP yang salah: banyak kamera melaporkan alamat yang tidak bisa dihubungi.
            ptz = "<tt:PTZ><tt:XAddr>http://10.255.255.1:8899/onvif/ptz_service</tt:XAddr></tt:PTZ>" if self.ptz else ""
            return (
                "<tds:GetCapabilitiesResponse><tds:Capabilities>"
                f"<tt:Media><tt:XAddr>http://10.255.255.1:8899{MEDIA}</tt:XAddr></tt:Media>{ptz}"
                "</tds:Capabilities></tds:GetCapabilitiesResponse>"
            )
        if path == MEDIA and operation == "GetProfiles":
            ptz = '<tt:PTZConfiguration token="p1"><tt:Name>p1</tt:Name></tt:PTZConfiguration>' if self.ptz else ""
            main = PROFILE.format(token="utama", name="Utama", width=1280, height=720, ptz=ptz)
            small = PROFILE.format(token="kecil", name="Kecil", width=640, height=360, ptz="")
            return f"<trt:GetProfilesResponse>{main}{small}</trt:GetProfilesResponse>"
        if path == MEDIA and operation == "GetStreamUri":
            token = next((node.text or "" for node in request.iter() if local(node.tag) == "ProfileToken"), "")
            return (
                f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://192.168.1.50:554/{token}</tt:Uri>"
                "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect><tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
                "<tt:Timeout>PT60S</tt:Timeout></trt:MediaUri></trt:GetStreamUriResponse>"
            )
        if path == PTZ and self.ptz:
            return self._ptz_reply(operation, request)
        return None

    def _ptz_reply(self, operation: str, request: ET.Element) -> str | None:
        def first(name: str) -> str:
            return next((node.text or "" for node in request.iter() if local(node.tag) == name), "")

        def invalid(reason: str) -> str:
            return FAULT.format(code="ter:InvalidArgVal", reason=reason)

        def axis(parent: str, name: str) -> float | None:
            node = next((item for item in request.iter() if local(item.tag) == parent), None)
            return float(node.get(name)) if node is not None and node.get(name) is not None else None

        if operation not in ("ContinuousMove", "Stop", "GetPresets", "GotoPreset"):
            return None
        profile = first("ProfileToken")
        if profile != PTZ_PROFILE:
            return invalid("Unknown profile token")
        with self._lock:
            if operation == "ContinuousMove":
                self.moves.append((profile, axis("PanTilt", "x"), axis("PanTilt", "y"), axis("Zoom", "x")))
                return "<tptz:ContinuousMoveResponse/>"
            if operation == "Stop":
                self.stops.append(profile)
                return "<tptz:StopResponse/>"
            if operation == "GetPresets":
                items = "".join(
                    f"<tptz:Preset{'' if token is None else f' token={chr(34)}{token}{chr(34)}'}>"
                    f"{'' if name is None else f'<tt:Name>{name}</tt:Name>'}</tptz:Preset>"
                    for token, name in self.presets
                )
                return f"<tptz:GetPresetsResponse>{items}</tptz:GetPresetsResponse>"
            token = first("PresetToken")
            if token not in {item[0] for item in self.presets}:
                return invalid("Unknown preset token")
            self.gotos.append((profile, token))
            return "<tptz:GotoPresetResponse/>"
