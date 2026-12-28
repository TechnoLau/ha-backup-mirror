"""A small in-process Google Drive v3 mock for the test suite."""

from __future__ import annotations

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def _unescape_query(value: str) -> str:
    return value.replace("\\'", "'").replace("\\\\", "\\")


class GDriveState:
    def __init__(self) -> None:
        self.folders: dict[str, dict] = {}
        self.files: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.token_calls = 0
        self.folder_creates = 0
        self.file_creates = 0
        self._counter = 0
        self.access_token = "test-access-token"
        self.lock = threading.Lock()
        self.fail_upload_once = False

    def next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockGDrive/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> GDriveState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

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
        return self.rfile.read(length)

    def _record(self, method: str, path: str, query: dict, body: bytes) -> None:
        with self.state.lock:
            self.state.requests.append(
                {"method": method, "path": path, "query": query, "length": len(body)}
            )

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if status not in (204, 304):
            self.send_header("Content-Length", "0")
        self.end_headers()

    def _authorized(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {self.state.access_token}"

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._send_json(401, {"error": {"message": "Invalid Credentials"}})
        return False

    def _base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    # ------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        body = self._body()
        self._record("POST", parsed.path, query, body)

        if parsed.path == "/token":
            self._handle_token(body)
            return
        if not self._require_auth():
            return
        if parsed.path == "/drive/v3/files":
            self._handle_create_folder(body)
            return
        if parsed.path == "/upload/drive/v3/files":
            self._handle_start_upload(query, body)
            return
        self._send_json(404, {"error": {"message": "Not found"}})

    def _handle_token(self, body: bytes) -> None:
        form = parse_qs(body.decode("utf-8"))
        required = ("client_id", "client_secret", "refresh_token", "grant_type")
        if any(not form.get(key) for key in required) or form.get("grant_type") != ["refresh_token"]:
            self._send_json(400, {"error": "invalid_request"})
            return
        self.state.token_calls += 1
        self._send_json(
            200,
            {
                "access_token": self.state.access_token,
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    def _handle_create_folder(self, body: bytes) -> None:
        if self.headers.get("Content-Length") in (None, "0"):
            metadata = {}
        else:
            metadata = json.loads(body.decode("utf-8"))
        if metadata.get("mimeType") != "application/vnd.google-apps.folder":
            self._send_json(400, {"error": {"message": "Not a folder"}})
            return
        parents = metadata.get("parents") or ["root"]
        folder_id = self.state.next_id("folder")
        self.state.folders[folder_id] = {
            "id": folder_id,
            "name": metadata.get("name", ""),
            "parents": parents,
        }
        self.state.folder_creates += 1
        self._send_json(200, {"id": folder_id, "name": metadata.get("name", "")})

    def _handle_start_upload(self, query: dict, body: bytes) -> None:
        if query.get("uploadType") != ["resumable"]:
            self._send_json(400, {"error": {"message": "Expected uploadType=resumable"}})
            return
        metadata = json.loads(body.decode("utf-8"))
        parents = metadata.get("parents") or []
        if not parents:
            self._send_json(400, {"error": {"message": "Missing parents"}})
            return
        file_id = self.state.next_id("file")
        session_id = uuid.uuid4().hex
        try:
            total = int(self.headers.get("X-Upload-Content-Length", "0"))
        except ValueError:
            total = 0
        self.state.sessions[session_id] = {
            "metadata": metadata,
            "folder_id": parents[0],
            "total": total,
            "data": bytearray(),
            "file_id": file_id,
            "completed": False,
        }
        self._send_empty(
            200,
            headers={"Location": f"{self._base_url()}/upload-session/{session_id}"},
        )

    # ------------------------------------------------------------------
    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        body = self._body()
        self._record("PUT", parsed.path, query, body)
        if not self._require_auth():
            return
        match = re.fullmatch(r"/upload-session/([^/]+)", parsed.path)
        if not match:
            self._send_json(404, {"error": {"message": "Not found"}})
            return
        session = self.state.sessions.get(match.group(1))
        if session is None:
            self._send_json(404, {"error": {"message": "Upload session not found"}})
            return
        if self.state.fail_upload_once:
            self.state.fail_upload_once = False
            self._send_json(500, {"error": {"message": "simulated transient failure"}})
            return
        content_range = self.headers.get("Content-Range", "")
        if content_range.startswith("bytes */"):
            self._upload_status(session)
            return
        chunk_match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
        if not chunk_match:
            self._send_json(400, {"error": {"message": f"Invalid Content-Range: {content_range}"}})
            return
        start = int(chunk_match.group(1))
        end = int(chunk_match.group(2))
        total = int(chunk_match.group(3))
        if total != session["total"] or start != len(session["data"]) or end - start + 1 != len(body):
            self._send_json(400, {"error": {"message": "Chunk out of order"}})
            return
        session["data"].extend(body)
        if len(session["data"]) >= session["total"]:
            self._finish_upload(session)
            return
        self._send_empty(
            308,
            headers={"Range": f"bytes=0-{len(session['data']) - 1}"},
        )

    def _upload_status(self, session: dict) -> None:
        if session["completed"]:
            self._send_json(200, self._file_json(session["file_id"]))
            return
        offset = len(session["data"])
        if offset > 0:
            self._send_empty(308, headers={"Range": f"bytes=0-{offset - 1}"})
        else:
            self._send_empty(308)

    def _finish_upload(self, session: dict) -> None:
        metadata = dict(session["metadata"])
        metadata["parents"] = [session["folder_id"]]
        file_id = session["file_id"]
        self.state.files[file_id] = {
            "id": file_id,
            "name": metadata.get("name", ""),
            "mimeType": metadata.get("mimeType", "application/octet-stream"),
            "parents": [session["folder_id"]],
            "appProperties": dict(metadata.get("appProperties") or {}),
            "content": bytes(session["data"]),
            "size": len(session["data"]),
        }
        session["completed"] = True
        self.state.file_creates += 1
        self._send_json(200, self._file_json(file_id))

    def _file_json(self, file_id: str) -> dict:
        file_obj = self.state.files[file_id]
        return {
            "id": file_id,
            "name": file_obj["name"],
            "size": str(file_obj["size"]),
        }

    # ------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        self._record("GET", parsed.path, query, b"")
        if not self._require_auth():
            return
        if parsed.path != "/drive/v3/files":
            self._send_json(404, {"error": {"message": "Not found"}})
            return
        q = (query.get("q") or [""])[0]
        files: list[dict] = []
        if "mimeType = 'application/vnd.google-apps.folder'" in q:
            name_match = re.search(r"name = '((?:[^'\\]|\\.)*)'", q)
            parent_match = re.search(r"'([^']+)' in parents", q)
            if name_match and parent_match:
                name = _unescape_query(name_match.group(1))
                parent = parent_match.group(1)
                for folder in self.state.folders.values():
                    if folder["name"] == name and parent in folder["parents"]:
                        files.append({"id": folder["id"], "name": folder["name"]})
        elif "appProperties has" in q:
            value_match = re.search(r"value='((?:[^'\\]|\\.)*)'", q)
            parent_match = re.search(r"'([^']+)' in parents", q)
            if value_match and parent_match:
                value = _unescape_query(value_match.group(1))
                parent = parent_match.group(1)
                for file_obj in self.state.files.values():
                    props = file_obj.get("appProperties", {})
                    if props.get("ha_backup_slug") == value and parent in file_obj["parents"]:
                        files.append(
                            {
                                "id": file_obj["id"],
                                "name": file_obj["name"],
                                "size": str(file_obj["size"]),
                            }
                        )
        self._send_json(200, {"files": files})

    # ------------------------------------------------------------------
    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        self._record("DELETE", parsed.path, query, b"")
        if not self._require_auth():
            return
        match = re.fullmatch(r"/drive/v3/files/([^/]+)", parsed.path)
        if not match:
            self._send_json(404, {"error": {"message": "Not found"}})
            return
        file_id = match.group(1)
        if file_id in self.state.files:
            del self.state.files[file_id]
            self._send_empty(204)
            return
        self._send_json(404, {"error": {"message": "File not found"}})


class MockGDriveServer:
    def __init__(self, *, access_token: str = "test-access-token") -> None:
        self.state = GDriveState()
        self.state.access_token = access_token
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def root_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def token_url(self) -> str:
        return f"{self.root_url}/token"

    @property
    def api_base(self) -> str:
        return f"{self.root_url}/drive/v3"

    @property
    def upload_base(self) -> str:
        return f"{self.root_url}/upload/drive/v3"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def max_upload_chunk(self) -> int:
        return max(
            (
                request["length"]
                for request in self.state.requests
                if request["method"] == "PUT" and request["path"].startswith("/upload-session/")
            ),
            default=0,
        )
