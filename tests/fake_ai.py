"""Server AI tiruan untuk tes: meniru format chat completions di 127.0.0.1, tanpa internet."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeAi:
    """Server HTTP lokal yang mencatat permintaan dan menjawab seperti penyedia chat completions."""

    def __init__(
        self,
        reply: str | list | None = "Rekap tenang. Ada beberapa orang lewat.",
        status: int = 200,
        raw: bytes | None = None,
        delay: float = 0.0,
    ) -> None:
        self.reply = reply
        self.status = status
        self.raw = raw
        self.delay = delay
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    parsed = json.loads(body) if body else None
                except ValueError:
                    parsed = None
                with owner._lock:
                    owner.requests.append({"path": self.path, "headers": dict(self.headers.items()), "body": parsed})
                if owner.delay:
                    time.sleep(owner.delay)
                data = owner._answer()
                try:
                    self.send_response(owner.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=lambda: self._server.serve_forever(poll_interval=0.05), daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _answer(self) -> bytes:
        if self.raw is not None:
            return self.raw
        if self.status >= 400:
            return json.dumps({"error": {"message": "galat tiruan"}}).encode("utf-8")
        return json.dumps({"choices": [{"message": {"role": "assistant", "content": self.reply}}]}).encode("utf-8")
