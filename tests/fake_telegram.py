"""Server Telegram tiruan untuk tes: menjawab seperti Bot API, tanpa internet."""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

# Kolom yang selalu dikirim Telegram pada jawaban getChat dan diwajibkan python-telegram-bot 22.
FULL_CHAT_EXTRAS = {
    "accent_color_id": 0,
    "max_reaction_count": 11,
    "accepted_gift_types": {
        "unlimited_gifts": True,
        "limited_gifts": True,
        "unique_gifts": True,
        "premium_subscription": True,
        "gifts_from_channels": False,
    },
}


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, dict]]:
    boundary = content_type.split("boundary=", 1)[1].strip().strip('"').encode("ascii")
    fields: dict[str, str] = {}
    files: dict[str, dict] = {}
    for chunk in body.split(b"--" + boundary):
        if not chunk.startswith(b"\r\n") or not chunk.endswith(b"\r\n"):
            continue
        head, _, content = chunk[2:-2].partition(b"\r\n\r\n")
        header = head.decode("utf-8", errors="replace")
        name = re.search(r'name="([^"]*)"', header)
        filename = re.search(r'filename="([^"]*)"', header)
        if name is None:
            continue
        if filename is not None:
            files[name.group(1)] = {"filename": filename.group(1), "size": len(content)}
        else:
            fields[name.group(1)] = content.decode("utf-8")
    return fields, files


def _parse_body(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, dict]]:
    if content_type.startswith("multipart/form-data"):
        return _parse_multipart(content_type, body)
    if content_type.startswith("application/x-www-form-urlencoded"):
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        return {key: values[-1] for key, values in parsed.items()}, {}
    if body:
        data = json.loads(body)
        return {key: value if isinstance(value, str) else json.dumps(value) for key, value in data.items()}, {}
    return {}, {}


class FakeTelegram:
    """Server HTTP lokal yang meniru Bot API: getMe, getChat, getUpdates, sendMessage, sendVideo, sendPhoto, setMyCommands."""

    def __init__(self, token: str, chats: list[dict] | None = None) -> None:
        self.token = token
        self.chats = {chat["id"]: chat for chat in (chats or [])}
        self.calls: list[dict] = []
        self._updates: list[dict] = []
        self._failures: list[dict] = []
        self._delays: list[dict] = []
        self._lock = threading.Lock()
        self._message_id = 0
        self._update_id = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, payload = owner._answer(self.path, self.headers.get("Content-Type", ""), body)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/bot"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def fail_next(
        self, status: int, description: str, method: str | None = None, retry_after: int | None = None, times: int = 1
    ) -> None:
        """Buat panggilan berikutnya (untuk satu metode, atau semua metode) dijawab dengan galat."""
        body: dict = {"ok": False, "error_code": status, "description": description}
        if retry_after is not None:
            body["parameters"] = {"retry_after": retry_after}
        with self._lock:
            self._failures.append({"method": method, "status": status, "body": body, "times": times})

    def delay(self, method: str, seconds: float, times: int = 1) -> None:
        """Tahan jawaban sebuah metode selama beberapa detik (tanpa memegang kunci server), untuk `times` panggilan."""
        with self._lock:
            self._delays.append({"method": method, "seconds": seconds, "times": times})

    def add_message(self, chat: dict, text: str = "halo", sender: dict | None = None) -> None:
        if sender is None and chat.get("type") == "private":
            sender = {"id": chat["id"], "is_bot": False, "first_name": chat.get("first_name", "")}
        self._add_update("message", chat, text, sender)

    def add_channel_post(self, chat: dict, text: str = "tes") -> None:
        self._add_update("channel_post", chat, text)

    def sent(self, method: str) -> list[dict]:
        with self._lock:
            return [call for call in self.calls if call["method"] == method]

    def _add_update(self, kind: str, chat: dict, text: str, sender: dict | None = None) -> None:
        with self._lock:
            self.chats.setdefault(chat["id"], chat)
            self._update_id += 1
            self._message_id += 1
            message = {"message_id": self._message_id, "date": int(time.time()), "chat": chat, "text": text}
            if sender is not None:
                message["from"] = sender
            self._updates.append({"update_id": self._update_id, kind: message})

    def _answer(self, path: str, content_type: str, body: bytes) -> tuple[int, dict]:
        prefix = f"/bot{self.token}/"
        if not path.startswith(prefix):
            return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
        method = path[len(prefix):].split("?")[0]
        fields, files = _parse_body(content_type, body)
        with self._lock:
            status, payload = self._dispatch(method, fields, files)
            pause = self._take_delay(method)
        if pause:
            time.sleep(pause)
        if method == "getUpdates" and not payload.get("result"):
            time.sleep(0.2)
        return status, payload

    def _take_delay(self, method: str) -> float:
        for item in self._delays:
            if item["method"] == method:
                item["times"] -= 1
                if item["times"] <= 0:
                    self._delays.remove(item)
                return item["seconds"]
        return 0.0

    def _dispatch(self, method: str, fields: dict[str, str], files: dict[str, dict]) -> tuple[int, dict]:
        for failure in self._failures:
            if failure["method"] in (None, method):
                failure["times"] -= 1
                if failure["times"] <= 0:
                    self._failures.remove(failure)
                return failure["status"], failure["body"]
        self.calls.append({"method": method, "fields": fields, "files": files})
        if method == "getMe":
            return 200, {"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "Bot Uji", "username": "uji_bot"}}
        if method == "getUpdates":
            offset = int(fields.get("offset") or 0)
            self._updates = [update for update in self._updates if update["update_id"] >= offset]
            return 200, {"ok": True, "result": list(self._updates)}
        if method == "setMyCommands":
            return 200, {"ok": True, "result": True}
        if method in ("getChat", "sendMessage", "sendVideo", "sendPhoto"):
            chat = self.chats.get(int(fields.get("chat_id") or 0))
            if chat is None:
                return 400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
            if method == "getChat":
                return 200, {"ok": True, "result": {**chat, **FULL_CHAT_EXTRAS}}
            self._message_id += 1
            message = {"message_id": self._message_id, "date": int(time.time()), "chat": chat}
            return 200, {"ok": True, "result": message}
        return 404, {"ok": False, "error_code": 404, "description": "Not Found"}
