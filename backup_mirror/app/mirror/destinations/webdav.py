"""WebDAV / OpenCloud / Nextcloud destination."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import requests

from ..config import DestinationConfig
from ..errors import DestinationError, ShutdownRequested
from ..models import DownloadedBackup
from .base import Destination

_LOGGER = logging.getLogger(__name__)

_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
)

# OpenCloud advertises a default maximum TUS chunk size of 10,000,000 bytes.
# Staying at 8 MiB is safely below that and far below Cloudflare's request
# body limits.
_MAX_TUS_CHUNK = 8 * 1024 * 1024


class _TusUnsupported(DestinationError):
    """TUS creation was rejected before any bytes were sent."""


class _WebDAVAuthError(DestinationError):
    """Authentication failed; retrying other URL candidates cannot help."""


class WebDAVDestination(Destination):
    """Mirror to WebDAV.

    Uses TUS when the server advertises it (OpenCloud does); this produces a
    single ``.tar`` file while still transferring it in chunks. Other WebDAV
    servers get a directory per snapshot containing numbered chunk files and a
    JSON manifest, because plain WebDAV cannot concatenate chunks server-side.
    """

    def __init__(self, config: DestinationConfig, chunk_size: int) -> None:
        super().__init__(config)
        if not config.is_webdav:
            raise ValueError("WebDAVDestination requires a WebDAV configuration")
        self.chunk_size = max(256 * 1024, int(chunk_size))
        self._session = requests.Session()
        self._session.verify = config.verify_tls
        self._session.headers.update({"User-Agent": "ha-backup-mirror/0.1.0"})
        if config.username or config.password:
            self._session.auth = (config.username, config.password)
        self._resolved_base: str | None = None
        self._folder_url: str | None = None
        self._tus_supported: bool | None = None

    # ------------------------------------------------------------------
    # generic helpers
    # ------------------------------------------------------------------
    def close(self) -> None:
        self._session.close()

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", (15, 300))
        try:
            return self._session.request(method, url, **kwargs)
        except requests.RequestException as err:
            # Do not include the URL: it may contain user/password if a user
            # accidentally supplied one in the config. Config validation rejects
            # that, but defence in depth is cheap.
            raise DestinationError(f"WebDAV {method}: Netzwerkfehler ({type(err).__name__})") from err

    def _check_auth(self, response: requests.Response, action: str) -> None:
        if response.status_code in (401, 403):
            raise _WebDAVAuthError(
                f"WebDAV {action}: Anmeldung fehlgeschlagen (HTTP {response.status_code}). "
                "Bitte Benutzername und App-Passwort/Token prüfen."
            )

    def _join_base(self, logical_path: str) -> str:
        if self._resolved_base is None:
            self._resolve_base()
        assert self._resolved_base is not None
        raw_parts = logical_path.strip("/").split("/")
        if any(part in ("", ".", "..") or "\\" in part for part in raw_parts):
            raise DestinationError("WebDAV: Ungültiger Remote-Pfad in der Zustandsdatenbank.")
        parts = [quote(part, safe="") for part in raw_parts if part]
        return self._resolved_base + "/".join(parts)

    def _join_folder(self, folder: str) -> str:
        if self._resolved_base is None:
            self._resolve_base()
        assert self._resolved_base is not None
        parts = [quote(part, safe="") for part in folder.strip("/").split("/") if part]
        return self._resolved_base + "/".join(parts) + "/"

    # ------------------------------------------------------------------
    # base URL discovery (bare host -> OpenCloud/Nextcloud user root)
    # ------------------------------------------------------------------
    def _resolve_base(self) -> None:
        if self._resolved_base is not None:
            return
        raw = self.config.url
        parsed = urlsplit(raw)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path.rstrip("/")

        candidates: list[str] = []

        def add(candidate: str) -> None:
            candidate = candidate.rstrip("/") + "/"
            if candidate not in candidates:
                candidates.append(candidate)

        add(raw)
        user_segment = quote(self.config.username, safe="") if self.config.username else ""
        if not path:
            if user_segment:
                add(f"{origin}/remote.php/dav/files/{user_segment}/")
            add(f"{origin}/remote.php/webdav/")
            add(f"{origin}/webdav/")
            add(f"{origin}/dav/")
        elif path in ("/remote.php/dav/files", "/remote.php/webdav", "/webdav", "/dav"):
            if path == "/remote.php/dav/files" and user_segment:
                add(f"{origin}/remote.php/dav/files/{user_segment}/")
            add(raw)
        else:
            add(raw)

        failures: list[str] = []
        for candidate in candidates:
            try:
                status = self._propfind_probe(candidate)
            except _WebDAVAuthError:
                raise
            except DestinationError as err:
                failures.append(f"{candidate} ({err})")
                continue
            if status == 207:
                self._resolved_base = candidate
                if candidate != raw.rstrip("/") + "/":
                    _LOGGER.info("WebDAV-Basis automatisch erkannt: %s", candidate)
                return
            failures.append(f"{candidate} (HTTP {status})")

        raise DestinationError(
            "WebDAV-Basis-URL konnte nicht erkannt werden. Bitte die vollständige WebDAV-URL "
            "(z. B. aus OpenCloud: 'WebDAV' im Info-Panel kopieren) eintragen. "
            f"Versucht: {'; '.join(failures[:4])}"
        )

    def _propfind_probe(self, url: str) -> int:
        response = self._request(
            "PROPFIND",
            url,
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            data=_PROPFIND_BODY,
            allow_redirects=True,
        )
        status = response.status_code
        response.close()
        self._check_auth(response, "Basis-URL prüfen")
        return status

    # ------------------------------------------------------------------
    # folder creation
    # ------------------------------------------------------------------
    def _ensure_folder(self) -> str:
        if self._folder_url is not None:
            return self._folder_url

        if self._resolved_base is None:
            self._resolve_base()
        assert self._resolved_base is not None

        current = self._resolved_base
        for part in self.config.folder.split("/"):
            if not part:
                continue
            current = current + quote(part, safe="") + "/"
            self._mkcol(current)

        self._folder_url = current
        return current

    def _mkcol(self, url: str) -> None:
        last_error = "Unbekannter Fehler"
        for attempt in range(3):
            try:
                response = self._request("MKCOL", url, timeout=(15, 120))
            except DestinationError as err:
                last_error = str(err)
                if attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise
            try:
                status = response.status_code
                self._check_auth(response, "Ordner anlegen")
                if status in (200, 201, 204):
                    return
                if status == 405:
                    # Already exists (RFC 4918).
                    return
                if status in (409, 423):
                    raise DestinationError(
                        f"WebDAV-Ordner '{url}' konnte nicht angelegt werden (HTTP {status}). "
                        "Existiert der übergeordnete Ordner?"
                    )
                if status == 507:
                    raise DestinationError("WebDAV-Speicher ist voll (HTTP 507).")
                if status >= 500 and attempt < 2:
                    last_error = f"HTTP {status}"
                    time.sleep(1 + attempt)
                    continue
                raise DestinationError(f"WebDAV-Ordner konnte nicht angelegt werden (HTTP {status}).")
            finally:
                response.close()
        raise DestinationError(f"WebDAV-Ordner konnte nicht angelegt werden: {last_error}")

    # ------------------------------------------------------------------
    # upload entry point
    # ------------------------------------------------------------------
    def upload(
        self,
        backup: DownloadedBackup,
        stem: str,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        folder_url = self._ensure_folder()
        filename = f"{stem}.tar"

        if self._supports_tus(folder_url):
            try:
                return self._upload_tus(
                    backup=backup,
                    stem=stem,
                    filename=filename,
                    folder_url=folder_url,
                    should_stop=should_stop,
                )
            except _TusUnsupported as err:
                _LOGGER.info(
                    "TUS wird von diesem WebDAV-Server doch nicht unterstützt (%s); "
                    "verwende Chunk-Ordner.",
                    err,
                )
                self._tus_supported = False
                # Continue with the universally supported chunk folder format.
        return self._upload_chunks(
            backup=backup,
            stem=stem,
            filename=filename,
            folder_url=folder_url,
            should_stop=should_stop,
        )

    def _supports_tus(self, folder_url: str) -> bool:
        if self._tus_supported is not None:
            return self._tus_supported
        try:
            response = self._request("OPTIONS", folder_url, timeout=(15, 60))
        except DestinationError:
            self._tus_supported = False
            return False
        try:
            self._check_auth(response, "TUS prüfen")
            headers = {name.lower(): value for name, value in response.headers.items()}
            advertised = any(name.startswith("tus-") for name in headers)
            server = headers.get("server", "").lower()
            # OpenCloud advertises tus via headers on WebDAV responses. The
            # server-name check is a harmless extra chance; creation is still
            # probed before any data is sent.
            self._tus_supported = advertised or "opencloud" in server
            return self._tus_supported
        finally:
            response.close()

    def _read_at(self, handle: Any, offset: int, length: int) -> bytes:
        handle.seek(offset)
        return handle.read(length)

    # ------------------------------------------------------------------
    # TUS upload (OpenCloud): one final tar file, chunked HTTP requests
    # ------------------------------------------------------------------
    def _upload_tus(
        self,
        *,
        backup: DownloadedBackup,
        stem: str,
        filename: str,
        folder_url: str,
        should_stop: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        target_url = folder_url + quote(filename, safe="")
        existing_status, existing_length = self._head(target_url)
        if existing_status == 200:
            if existing_length == backup.size:
                _LOGGER.info("WebDAV: '%s' ist bereits vollständig vorhanden.", filename)
                return self._file_ref(filename)
            raise DestinationError(
                f"WebDAV: '{filename}' existiert bereits mit anderer Größe "
                f"({existing_length} statt {backup.size} Bytes). Bitte den alten Stand prüfen."
            )
        if existing_status not in (404, 405, 410):
            raise DestinationError(f"WebDAV: HEAD vor TUS-Upload lieferte HTTP {existing_status}.")

        metadata_parts = [
            "filename " + base64.b64encode(filename.encode("utf-8")).decode("ascii"),
            "mtime " + base64.b64encode(str(int(backup.info.date.timestamp())).encode("ascii")).decode("ascii"),
        ]
        headers = {
            "Tus-Resumable": "1.0.0",
            "Upload-Length": str(backup.size),
            "Upload-Metadata": ",".join(metadata_parts),
        }
        try:
            response = self._request("POST", folder_url, headers=headers, data=b"", timeout=(15, 120))
        except DestinationError:
            raise
        try:
            self._check_auth(response, "TUS-Upload starten")
            if response.status_code in (404, 405, 501):
                raise _TusUnsupported(f"HTTP {response.status_code}")
            if response.status_code not in (200, 201, 202, 204):
                raise DestinationError(
                    f"WebDAV: TUS-Upload konnte nicht gestartet werden (HTTP {response.status_code})."
                )
            location = response.headers.get("Location")
            if not location:
                raise DestinationError("WebDAV: TUS-Antwort enthält keinen Location-Header.")
            upload_url = urljoin(response.url or folder_url, location)
        finally:
            response.close()

        chunk_size = min(self.chunk_size, _MAX_TUS_CHUNK)
        offset = 0
        attempt = 0
        with backup.path.open("rb") as handle:
            while offset < backup.size:
                if should_stop is not None and should_stop():
                    raise ShutdownRequested("Add-on wird beendet, TUS-Upload abgebrochen.")
                length = min(chunk_size, backup.size - offset)
                data = self._read_at(handle, offset, length)
                if not data:
                    raise DestinationError("WebDAV: Lokale Backupdatei endete vor der erwarteten Größe.")
                headers = {
                    "Tus-Resumable": "1.0.0",
                    "Upload-Offset": str(offset),
                    "Content-Type": "application/offset+octet-stream",
                }
                try:
                    response = self._request(
                        "PATCH",
                        upload_url,
                        headers=headers,
                        data=data,
                        timeout=(15, 300),
                    )
                except DestinationError:
                    offset = self._recover_tus_offset(upload_url, backup.size)
                    attempt += 1
                    if attempt > 5:
                        raise
                    continue

                try:
                    self._check_auth(response, "TUS-Chunk hochladen")
                    if response.status_code in (404, 410):
                        raise DestinationError(
                            "WebDAV: TUS-Upload-Session ist abgelaufen. Wird beim nächsten Versuch neu gestartet."
                        )
                    if response.status_code == 409:
                        offset = self._recover_tus_offset(upload_url, backup.size)
                        continue
                    if response.status_code == 413:
                        raise DestinationError(
                            "WebDAV: TUS-Chunk wurde als zu groß abgelehnt (HTTP 413). "
                            "Bitte 'chunk_size_mb' verkleinern (OpenCloud: höchstens 8)."
                        )
                    if response.status_code in (429, 500, 502, 503, 504):
                        # The server/Cloudflare may have processed nothing or part
                        # of the request. Ask TUS for the actual offset.
                        offset = self._recover_tus_offset(upload_url, backup.size)
                        attempt += 1
                        if attempt > 5:
                            raise DestinationError(
                                f"WebDAV: TUS-Chunk wiederholt mit HTTP {response.status_code} abgelehnt."
                            )
                        continue
                    if response.status_code not in (200, 204):
                        raise DestinationError(
                            f"WebDAV: TUS-Chunk lieferte HTTP {response.status_code}."
                        )
                    new_offset = response.headers.get("Upload-Offset")
                    if new_offset is None:
                        offset += len(data)
                    else:
                        try:
                            offset = int(new_offset)
                        except ValueError as err:
                            raise DestinationError("WebDAV: Ungültiger Upload-Offset in TUS-Antwort.") from err
                finally:
                    response.close()

        self._verify_upload(target_url, backup.size)
        _LOGGER.debug("WebDAV TUS-Upload abgeschlossen: %s", filename)
        return self._file_ref(filename)

    def _recover_tus_offset(self, upload_url: str, total_size: int) -> int:
        """Ask the TUS server how much it already has after a network error."""

        for delay in (1, 2, 4):
            time.sleep(delay)
            try:
                response = self._request(
                    "HEAD",
                    upload_url,
                    headers={"Tus-Resumable": "1.0.0"},
                    timeout=(15, 60),
                )
            except DestinationError:
                continue
            try:
                self._check_auth(response, "TUS-Status abfragen")
                if response.status_code == 404:
                    raise DestinationError("WebDAV: TUS-Session ist nach Netzwerkfehler nicht mehr vorhanden.")
                if response.status_code not in (200, 204):
                    continue
                value = response.headers.get("Upload-Offset")
                if value is None:
                    continue
                try:
                    offset = int(value)
                except ValueError:
                    continue
                if 0 <= offset <= total_size:
                    return offset
            finally:
                response.close()
        raise DestinationError("WebDAV: TUS-Upload-Status konnte nach Netzwerkfehler nicht ermittelt werden.")

    def _verify_upload(self, target_url: str, expected_size: int) -> None:
        last_status: int | None = None
        for delay in (0.0, 0.5, 1.0, 2.0, 4.0):
            if delay:
                time.sleep(delay)
            last_status, length = self._head(target_url)
            if last_status == 200 and length == expected_size:
                return
        raise DestinationError(
            f"WebDAV: Datei war nach TUS-Upload nicht mit erwarteter Größe auffindbar "
            f"(HTTP {last_status})."
        )

    def _head(self, url: str) -> tuple[int, int | None]:
        response = self._request("HEAD", url, allow_redirects=True, timeout=(15, 60))
        try:
            self._check_auth(response, "Datei prüfen")
            length = None
            raw = response.headers.get("Content-Length")
            if raw is not None and raw.isdigit():
                length = int(raw)
            return response.status_code, length
        finally:
            response.close()

    def _remote_path(self, *parts: str) -> str:
        """Logical path including the optional configured subfolder."""

        return "/".join(part for part in (self.config.folder, *parts) if part)

    def _file_ref(self, filename: str) -> dict[str, Any]:
        return {"kind": "webdav_file", "path": self._remote_path(filename)}

    # ------------------------------------------------------------------
    # chunk folder fallback (plain WebDAV; no server-side concatenation)
    # ------------------------------------------------------------------
    def _upload_chunks(
        self,
        *,
        backup: DownloadedBackup,
        stem: str,
        filename: str,
        folder_url: str,
        should_stop: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        dir_url = folder_url + quote(stem, safe="") + "/"
        manifest_url = dir_url + "manifest.json"

        # If a complete manifest from an earlier attempt exists, trust it only
        # when it describes exactly this backup.
        manifest_status, manifest_body = self._get_small(manifest_url)
        if manifest_status == 200:
            try:
                existing = json.loads(manifest_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                existing = None
            if (
                isinstance(existing, dict)
                and existing.get("slug") == backup.info.slug
                and existing.get("size") == backup.size
                and existing.get("sha256") == backup.sha256
            ):
                _LOGGER.info("WebDAV: Snapshot '%s' ist bereits vollständig vorhanden.", stem)
                return self._chunks_ref(stem)
            _LOGGER.warning(
                "WebDAV: Unvollständigen oder abweichenden Snapshot-Ordner '%s' gefunden; "
                "er wird für einen sauberen Neuversuch entfernt.",
                stem,
            )
            self._delete_chunks_dir(dir_url, manifest_body if manifest_status == 200 else None)

        self._mkcol(dir_url)

        chunk_count = max(1, math.ceil(backup.size / self.chunk_size))
        chunks: list[dict[str, Any]] = []
        with backup.path.open("rb") as handle:
            for index in range(chunk_count):
                if should_stop is not None and should_stop():
                    raise ShutdownRequested("Add-on wird beendet, WebDAV-Upload abgebrochen.")
                offset = index * self.chunk_size
                length = min(self.chunk_size, backup.size - offset)
                data = handle.read(length)
                if len(data) != length:
                    raise DestinationError("WebDAV: Lokale Backupdatei endete vor der erwarteten Größe.")
                chunk_name = f"part-{index:05d}.bin"
                chunk_url = dir_url + chunk_name
                chunks.append(
                    {
                        "name": chunk_name,
                        "size": length,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )

                existing_status, existing_length = self._head(chunk_url)
                if existing_status == 200 and existing_length == length:
                    _LOGGER.debug("WebDAV: Chunk %s/%s bereits vorhanden, überspringe.", index + 1, chunk_count)
                    continue
                if existing_status not in (200, 404, 405, 410):
                    raise DestinationError(f"WebDAV: HEAD für Chunk lieferte HTTP {existing_status}.")

                self._put_bytes(
                    chunk_url,
                    data,
                    action=f"Chunk {index + 1}/{chunk_count}",
                    should_stop=should_stop,
                )
                _LOGGER.debug("WebDAV: Chunk %s/%s hochgeladen.", index + 1, chunk_count)

        manifest = {
            "format": "ha-backup-mirror-chunks-v1",
            "slug": backup.info.slug,
            "name": backup.info.name,
            "backup_date": backup.info.date_iso,
            "filename": filename,
            "size": backup.size,
            "sha256": backup.sha256,
            "chunk_size": self.chunk_size,
            "chunks": chunks,
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        self._put_bytes(manifest_url, manifest_bytes, action="manifest.json", should_stop=should_stop)
        _LOGGER.debug("WebDAV: Manifest für '%s' geschrieben (%s Chunks).", stem, len(chunks))
        return self._chunks_ref(stem)

    def _chunks_ref(self, stem: str) -> dict[str, Any]:
        return {
            "kind": "webdav_chunks",
            "path": self._remote_path(stem),
            "directory": True,
        }

    def _get_small(self, url: str) -> tuple[int, bytes]:
        response = self._request("GET", url, timeout=(15, 120))
        try:
            self._check_auth(response, "Datei lesen")
            if response.status_code == 200:
                return 200, response.content
            if response.status_code in (404, 410):
                return response.status_code, b""
            raise DestinationError(f"WebDAV: GET lieferte HTTP {response.status_code}.")
        finally:
            response.close()

    def _put_bytes(
        self,
        url: str,
        data: bytes,
        *,
        action: str,
        should_stop: Callable[[], bool] | None,
    ) -> None:
        last_error = "Unbekannter Fehler"
        for attempt in range(3):
            if should_stop is not None and should_stop():
                raise ShutdownRequested("Add-on wird beendet, WebDAV-Upload abgebrochen.")
            try:
                response = self._request(
                    "PUT",
                    url,
                    data=data,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=(15, 300),
                )
            except DestinationError as err:
                last_error = str(err)
                if attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise
            try:
                status = response.status_code
                self._check_auth(response, action)
                if status in (200, 201, 204):
                    return
                if status == 413:
                    raise DestinationError(
                        f"WebDAV: {action}: Paket wurde als zu groß abgelehnt (HTTP 413). "
                        "Bitte 'chunk_size_mb' verkleinern."
                    )
                if status == 507:
                    raise DestinationError("WebDAV: Speicher voll (HTTP 507).")
                if status in (429, 500, 502, 503, 504) and attempt < 2:
                    last_error = f"HTTP {status}"
                    time.sleep(2 + attempt * 2)
                    continue
                raise DestinationError(f"WebDAV: {action} lieferte HTTP {status}.")
            finally:
                response.close()
        raise DestinationError(f"WebDAV: {action} fehlgeschlagen: {last_error}")

    # ------------------------------------------------------------------
    # deletion / retention
    # ------------------------------------------------------------------
    def delete(self, remote_ref: dict[str, Any]) -> None:
        kind = remote_ref.get("kind")
        logical_path = remote_ref.get("path")
        if not isinstance(logical_path, str) or not logical_path:
            raise DestinationError("WebDAV: Remote-Referenz enthält keinen Pfad.")

        if kind == "webdav_file":
            url = self._join_base(logical_path)
            self._delete_url(url)
            return
        if kind == "webdav_chunks":
            dir_url = self._join_base(logical_path).rstrip("/") + "/"
            manifest_status, manifest_body = self._get_small(dir_url + "manifest.json")
            self._delete_chunks_dir(dir_url, manifest_body if manifest_status == 200 else None)
            return
        raise DestinationError(f"WebDAV: Unbekannte Remote-Referenz '{kind}'.")

    def _delete_chunks_dir(self, dir_url: str, manifest_body: bytes | None) -> None:
        if manifest_body:
            try:
                manifest = json.loads(manifest_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as err:
                raise DestinationError("WebDAV: Manifest des zu löschenden Snapshots ist ungültig.") from err
            for chunk in manifest.get("chunks", []):
                name = chunk.get("name") if isinstance(chunk, dict) else None
                if (
                    isinstance(name, str)
                    and name
                    and "/" not in name
                    and "\\" not in name
                    and name not in (".", "..")
                ):
                    self._delete_url(dir_url + quote(name, safe=""))
        self._delete_url(dir_url + "manifest.json")
        self._delete_url(dir_url)

    def _delete_url(self, url: str) -> None:
        response = self._request("DELETE", url, timeout=(15, 120))
        try:
            self._check_auth(response, "Datei löschen")
            if response.status_code in (200, 202, 204, 404, 410):
                return
            raise DestinationError(f"WebDAV: Löschen lieferte HTTP {response.status_code}.")
        finally:
            response.close()
