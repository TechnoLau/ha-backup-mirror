"""A tiny Supervisor backup API mock for tests."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class SupervisorState:
    def __init__(self) -> None:
        self.backups: list[dict] = []
        self.downloads: dict[str, dict[str, bytes]] = {}
        self.requests: list[dict] = []
        self.token = "test-token"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> SupervisorState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {self.state.token}"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        self.state.requests.append({"path": parsed.path, "query": query})
        if not self._authorized():
            self._send_json(401, {"message": "Unauthorized"})
            return
        if parsed.path == "/backups":
            self._send_json(200, {"backups": self.state.backups})
            return
        prefix = "/backups/"
        suffix = "/download"
        if parsed.path.startswith(prefix) and parsed.path.endswith(suffix):
            slug = parsed.path[len(prefix) : -len(suffix)]
            per_location = self.state.downloads.get(slug)
            if per_location is None:
                self._send_bytes(404, b"")
                return
            location = (query.get("location") or [None])[0]
            body = per_location.get(location) if location is not None else per_location.get("default")
            if body is None:
                self._send_bytes(404, b"")
                return
            self._send_bytes(200, body)
            return
        self._send_json(404, {"message": "Not found"})


class MockSupervisorServer:
    def __init__(self) -> None:
        self.state = SupervisorState()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def root_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
