"""A small in-process WebDAV + TUS mock server for the test suite."""

from __future__ import annotations

import base64
import re
import threading
import uuid
import xml.sax.saxutils as saxutils
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit


def _clean_path(raw_path: str) -> str:
    path = unquote(urlsplit(raw_path).path)
    path = re.sub(r"/{2,}", "/", path)
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") or "/"


def _parent(path: str) -> str:
    if path == "/":
        return "/"
    return path.rsplit("/", 1)[0] or "/"


class WebDAVState:
    def __init__(self, *, enable_tus: bool = False, username: str = "alice", password: str = "secret") -> None:
        self.enable_tus = enable_tus
        self.username = username
        self.password = password
        self.dirs: set[str] = set()
        self.files: dict[str, bytes] = {}
        self.tus_sessions: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.fail_patch_once = False

    def add_dir(self, path: str) -> None:
        self.dirs.add(_clean_path(path))

    def all_paths(self) -> list[str]:
        return sorted(self.dirs | set(self.files))


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockWebDAV/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> WebDAVState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        return decoded == f"{self.state.username}:{self.state.password}"

    def _send(self, status: int, *, body: bytes = b"", headers: dict[str, str] | None = None, head: bool = False) -> None:
        self.send_response(status)
        send_headers = dict(headers or {})
        if status not in (204, 304):
            send_headers.setdefault("Content-Length", str(len(body)))
        for key, value in send_headers.items():
            self.send_header(key, value)
        self.end_headers()
        if not head and body and status not in (204, 304):
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _body(self) -> bytes:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return b""
        try:
            length = int(raw)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        try:
            return self.rfile.read(length)
        except (BrokenPipeError, ConnectionResetError):
            return b""

    def _record(self, method: str, path: str, body: bytes) -> None:
        with self.state.lock:
            self.state.requests.append({"method": method, "path": path, "length": len(body)})

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._send(401, headers={"WWW-Authenticate": 'Basic realm="mock"'})
        return False

    def _path(self) -> str:
        return _clean_path(self.path)

    # ------------------------------------------------------------------
    # WebDAV methods
    # ------------------------------------------------------------------
    def do_PROPFIND(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("PROPFIND", path, body)
        if not self._require_auth():
            return
        seen = path in self.state.dirs or path in self.state.files
        if not seen:
            self._send(404)
            return
        depth = self.headers.get("Depth", "0")
        body_xml = self._propfind_xml(path, depth).encode("utf-8")
        self._send(207, body=body_xml, headers={"Content-Type": "application/xml; charset=utf-8"})

    def _propfind_xml(self, path: str, depth: str) -> str:
        entries: list[tuple[str, bool]] = [(path, path in self.state.dirs)]
        if depth == "1" and path in self.state.dirs:
            for child in sorted(self.state.files):
                if _parent(child) == path:
                    entries.append((child, False))
            for child in sorted(self.state.dirs):
                if _parent(child) == path and child != path:
                    entries.append((child, True))
        parts = ['<?xml version="1.0" encoding="utf-8"?>', '<d:multistatus xmlns:d="DAV:">']
        for entry_path, is_dir in entries:
            href = quote(entry_path, safe="/") + ("/" if is_dir else "")
            parts.append("<d:response>")
            parts.append(f"<d:href>{saxutils.escape(href)}</d:href>")
            parts.append("<d:propstat><d:prop>")
            if is_dir:
                parts.append("<d:resourcetype><d:collection/></d:resourcetype>")
            else:
                parts.append("<d:resourcetype/>")
                parts.append(f"<d:getcontentlength>{len(self.state.files.get(entry_path, b''))}</d:getcontentlength>")
            parts.append("</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>")
            parts.append("</d:response>")
        parts.append("</d:multistatus>")
        return "".join(parts)

    def do_OPTIONS(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("OPTIONS", path, body)
        if not self._require_auth():
            return
        headers = {"Allow": "OPTIONS, PROPFIND, MKCOL, HEAD, GET, PUT, DELETE, POST, PATCH"}
        if self.state.enable_tus:
            headers.update(
                {
                    "Tus-Resumable": "1.0.0",
                    "Tus-Version": "1.0.0",
                    "Tus-Extension": "creation,creation-with-upload",
                }
            )
        self._send(204, headers=headers)

    def do_MKCOL(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("MKCOL", path, body)
        if not self._require_auth():
            return
        if path in self.state.dirs or path in self.state.files:
            self._send(405)
            return
        parent = _parent(path)
        if parent != "/" and parent not in self.state.dirs:
            self._send(409)
            return
        self.state.dirs.add(path)
        self._send(201)

    def do_HEAD(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("HEAD", path, body)
        if not self._require_auth():
            return
        if path.startswith("/tus/"):
            self._tus_head(path)
            return
        if path in self.state.files:
            data = self.state.files[path]
            self._send(200, headers={"Content-Length": str(len(data)), "Content-Type": "application/octet-stream"}, head=True)
            return
        if path in self.state.dirs:
            self._send(200, head=True)
            return
        self._send(404, head=True)

    def do_GET(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("GET", path, body)
        if not self._require_auth():
            return
        if path in self.state.files:
            self._send(200, body=self.state.files[path], headers={"Content-Type": "application/octet-stream"})
            return
        self._send(404)

    def do_PUT(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("PUT", path, body)
        if not self._require_auth():
            return
        parent = _parent(path)
        if parent != "/" and parent not in self.state.dirs:
            self._send(409)
            return
        if path in self.state.dirs:
            self._send(405)
            return
        existed = path in self.state.files
        self.state.files[path] = body
        self._send(204 if existed else 201)

    def do_DELETE(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("DELETE", path, body)
        if not self._require_auth():
            return
        if path in self.state.files:
            del self.state.files[path]
            self._send(204)
            return
        if path in self.state.dirs:
            prefix = path + "/"
            for file_path in [p for p in self.state.files if p.startswith(prefix)]:
                del self.state.files[file_path]
            for dir_path in sorted([p for p in self.state.dirs if p.startswith(prefix)], key=len, reverse=True):
                self.state.dirs.discard(dir_path)
            self.state.dirs.discard(path)
            self._send(204)
            return
        self._send(404)

    # ------------------------------------------------------------------
    # TUS methods
    # ------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("POST", path, body)
        if not self._require_auth():
            return
        if not self.state.enable_tus or path not in self.state.dirs:
            self._send(405)
            return
        try:
            total = int(self.headers.get("Upload-Length", ""))
        except ValueError:
            self._send(400)
            return
        metadata = self._parse_metadata(self.headers.get("Upload-Metadata", ""))
        filename = metadata.get("filename")
        if not filename or "/" in filename or not total:
            self._send(400)
            return
        upload_id = uuid.uuid4().hex
        self.state.tus_sessions[upload_id] = {
            "folder": path,
            "filename": filename,
            "total": total,
            "data": bytearray(),
            "completed": False,
            "file_path": None,
        }
        self._send(
            201,
            headers={
                "Location": f"/tus/{upload_id}",
                "Tus-Resumable": "1.0.0",
            },
        )

    def do_PATCH(self) -> None:  # noqa: N802
        body = self._body()
        path = self._path()
        self._record("PATCH", path, body)
        if not self._require_auth():
            return
        session = self._session_for(path)
        if session is None:
            self._send(404)
            return
        if self.state.fail_patch_once:
            self.state.fail_patch_once = False
            self._send(500)
            return
        try:
            offset = int(self.headers.get("Upload-Offset", ""))
        except ValueError:
            self._send(400)
            return
        if session["completed"]:
            self._send(204, headers={"Upload-Offset": str(session["total"]), "Tus-Resumable": "1.0.0"})
            return
        if offset != len(session["data"]):
            self._send(409, headers={"Upload-Offset": str(len(session["data"]))})
            return
        session["data"].extend(body)
        if len(session["data"]) > session["total"]:
            self._send(413)
            return
        if len(session["data"]) == session["total"]:
            file_path = session["folder"].rstrip("/") + "/" + session["filename"]
            self.state.files[file_path] = bytes(session["data"])
            session["completed"] = True
            session["file_path"] = file_path
        self._send(
            204,
            headers={
                "Upload-Offset": str(len(session["data"])),
                "Tus-Resumable": "1.0.0",
            },
        )

    def _tus_head(self, path: str) -> None:
        session = self._session_for(path)
        if session is None:
            self._send(404, head=True)
            return
        self._send(
            200,
            headers={
                "Upload-Offset": str(len(session["data"])),
                "Upload-Length": str(session["total"]),
                "Tus-Resumable": "1.0.0",
            },
            head=True,
        )

    def _session_for(self, path: str) -> dict | None:
        if not path.startswith("/tus/"):
            return None
        upload_id = path[len("/tus/") :]
        return self.state.tus_sessions.get(upload_id)

    @staticmethod
    def _parse_metadata(raw: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            key, _, encoded = item.partition(" ")
            if not encoded:
                continue
            try:
                result[key] = base64.b64decode(encoded).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue
        return result


class MockWebDAVServer:
    def __init__(self, *, enable_tus: bool = False, username: str = "alice", password: str = "secret") -> None:
        self.state = WebDAVState(enable_tus=enable_tus, username=username, password=password)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def root_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def max_request_length(self, methods: tuple[str, ...] = ("PUT", "PATCH")) -> int:
        return max(
            (item["length"] for item in self.state.requests if item["method"] in methods),
            default=0,
        )
