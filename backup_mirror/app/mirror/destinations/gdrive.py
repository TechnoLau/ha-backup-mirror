"""Google Drive destination using the Drive v3 REST API."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import requests

from ..config import DestinationConfig
from ..errors import DestinationError, ShutdownRequested
from ..models import DownloadedBackup
from .base import Destination

_LOGGER = logging.getLogger(__name__)

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
CHUNK_ALIGNMENT = 256 * 1024  # Google requires multiples of 256 KiB


class GDriveDestination(Destination):
    """Upload backups as single ``.tar`` files with resumable HTTP requests."""

    def __init__(
        self,
        config: DestinationConfig,
        chunk_size: int,
        *,
        session: requests.Session | None = None,
        token_url: str = GOOGLE_TOKEN_URL,
        api_base: str = DRIVE_API_BASE,
        upload_base: str = DRIVE_UPLOAD_BASE,
    ) -> None:
        super().__init__(config)
        if config.type != "gdrive":
            raise ValueError("GDriveDestination requires a Google Drive configuration")
        aligned = max(CHUNK_ALIGNMENT, (int(chunk_size) // CHUNK_ALIGNMENT) * CHUNK_ALIGNMENT)
        self.chunk_size = aligned
        self._session = session or requests.Session()
        self._token_url = token_url
        self._api_base = api_base.rstrip("/")
        self._upload_base = upload_base.rstrip("/")
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self._folder_id: str | None = None

    def close(self) -> None:
        self._session.close()

    # ------------------------------------------------------------------
    # OAuth token handling
    # ------------------------------------------------------------------
    def _refresh_access_token(self) -> None:
        data = {
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "refresh_token": self.config.refresh_token,
            "grant_type": "refresh_token",
        }
        try:
            response = self._session.post(self._token_url, data=data, timeout=(15, 60))
        except requests.RequestException as err:
            raise DestinationError(
                f"Google Drive: Token-Aktualisierung fehlgeschlagen ({type(err).__name__})."
            ) from err
        try:
            if response.status_code != 200:
                detail = ""
                try:
                    payload = response.json()
                    detail = str(payload.get("error_description") or payload.get("error") or "")
                except ValueError:
                    pass
                hint = ""
                if detail in ("invalid_grant", "Token has been expired or revoked.") or "invalid_grant" in detail:
                    hint = (
                        " Der Refresh-Token ist ungültig oder abgelaufen. Bitte mit "
                        "tools/google_oauth.py neu erzeugen. Bei Google-Apps im Status "
                        "'Testing' laufen Refresh-Tokens nach 7 Tagen ab."
                    )
                raise DestinationError(
                    f"Google Drive: OAuth-Token konnte nicht erneuert werden "
                    f"(HTTP {response.status_code}{': ' + detail if detail else ''}).{hint}"
                )
            try:
                payload = response.json()
            except ValueError as err:
                raise DestinationError("Google Drive: Token-Endpunkt lieferte kein gültiges JSON.") from err
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise DestinationError("Google Drive: Token-Endpunkt lieferte kein access_token.")
            expires_in = payload.get("expires_in", 3600)
            try:
                expires_in_int = int(expires_in)
            except (TypeError, ValueError):
                expires_in_int = 3600
            self._access_token = token
            self._token_expires_at = time.time() + max(0, expires_in_int - 60)
        finally:
            response.close()

    def _ensure_token(self) -> str:
        if self._access_token is None or time.time() >= self._token_expires_at:
            self._refresh_access_token()
        assert self._access_token is not None
        return self._access_token

    def _drive_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: tuple[int, int] = (15, 60),
        **kwargs: Any,
    ) -> requests.Response:
        """Perform an authenticated request, refreshing once on HTTP 401."""

        for auth_attempt in range(2):
            request_headers = {"Authorization": f"Bearer {self._ensure_token()}"}
            if headers:
                request_headers.update(headers)
            try:
                response = self._session.request(
                    method,
                    url,
                    headers=request_headers,
                    timeout=timeout,
                    **kwargs,
                )
            except requests.RequestException as err:
                raise DestinationError(
                    f"Google Drive: Netzwerkfehler bei {method} ({type(err).__name__})."
                ) from err
            if response.status_code == 401 and auth_attempt == 0:
                response.close()
                self._access_token = None
                self._token_expires_at = 0.0
                self._refresh_access_token()
                continue
            return response
        raise DestinationError("Google Drive: Anmeldung nach Token-Erneuerung weiterhin abgelehnt.")

    @staticmethod
    def _error_from_response(response: requests.Response) -> str:
        message = ""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    message = str(error.get("message") or "")
                elif isinstance(error, str):
                    message = error
                if not message:
                    message = str(payload.get("error_description") or "")
        except ValueError:
            pass
        message = message.strip().replace("\n", " ")
        if len(message) > 250:
            message = message[:250] + "…"
        return f"HTTP {response.status_code}{': ' + message if message else ''}"

    @staticmethod
    def _escape_query(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    # ------------------------------------------------------------------
    # Drive helpers
    # ------------------------------------------------------------------
    def _list_files(self, query: str, fields: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(20):
            params: dict[str, str] = {
                "q": query,
                "fields": f"nextPageToken, {fields}",
                "pageSize": "100",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            response = self._drive_request("GET", f"{self._api_base}/files", params=params, timeout=(15, 60))
            try:
                if response.status_code != 200:
                    raise DestinationError(
                        f"Google Drive: Dateisuche fehlgeschlagen ({self._error_from_response(response)})."
                    )
                try:
                    payload = response.json()
                except ValueError as err:
                    raise DestinationError("Google Drive: Dateisuche lieferte kein gültiges JSON.") from err
                files = payload.get("files")
                if isinstance(files, list):
                    results.extend(item for item in files if isinstance(item, dict))
                page_token = payload.get("nextPageToken") if isinstance(payload.get("nextPageToken"), str) else None
                if not page_token:
                    break
            finally:
                response.close()
        return results

    def _ensure_folder(self) -> str:
        if self._folder_id:
            return self._folder_id
        parent = "root"
        escaped_parent = self._escape_query(parent)
        escaped_name = self._escape_query(self.config.folder)
        query = (
            f"name = '{escaped_name}' and mimeType = 'application/vnd.google-apps.folder' "
            f"and trashed = false and '{escaped_parent}' in parents"
        )
        files = self._list_files(query, "files(id,name)")
        if files:
            folder_id = files[0].get("id")
            if isinstance(folder_id, str) and folder_id:
                self._folder_id = folder_id
                _LOGGER.debug("Google Drive: vorhandener Ordner '%s' wird verwendet.", self.config.folder)
                return folder_id

        metadata = {
            "name": self.config.folder,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent],
        }
        response = self._drive_request(
            "POST",
            f"{self._api_base}/files",
            params={"supportsAllDrives": "true", "fields": "id,name"},
            json=metadata,
            timeout=(15, 60),
        )
        try:
            if response.status_code not in (200, 201):
                raise DestinationError(
                    f"Google Drive: Ordner '{self.config.folder}' konnte nicht angelegt werden "
                    f"({self._error_from_response(response)})."
                )
            try:
                payload = response.json()
            except ValueError as err:
                raise DestinationError("Google Drive: Ordneranlage lieferte kein gültiges JSON.") from err
            folder_id = payload.get("id")
            if not isinstance(folder_id, str) or not folder_id:
                raise DestinationError("Google Drive: Ordneranlage lieferte keine Ordner-ID.")
            self._folder_id = folder_id
            _LOGGER.info("Google Drive: Ordner '%s' wurde erstellt.", self.config.folder)
            return folder_id
        finally:
            response.close()

    def _find_existing_upload(self, backup: DownloadedBackup, folder_id: str) -> str | None:
        escaped_slug = self._escape_query(backup.info.slug)
        escaped_folder = self._escape_query(folder_id)
        query = (
            f"appProperties has {{ key='ha_backup_mirror_slug' and value='{escaped_slug}' }} "
            f"and '{escaped_folder}' in parents and trashed = false"
        )
        files = self._list_files(query, "files(id,name,size)")
        for item in files:
            file_id = item.get("id")
            if not isinstance(file_id, str) or not file_id:
                continue
            raw_size = item.get("size")
            if raw_size is not None:
                try:
                    size = int(raw_size)
                except (TypeError, ValueError):
                    size = None
                if size is not None and size != backup.size:
                    raise DestinationError(
                        f"Google Drive: Eine Kopie von Backup '{backup.info.slug}' existiert bereits "
                        f"mit anderer Größe ({size} statt {backup.size} Bytes). Bitte die alte Kopie prüfen."
                    )
            return file_id
        return None

    # ------------------------------------------------------------------
    # upload
    # ------------------------------------------------------------------
    def upload(
        self,
        backup: DownloadedBackup,
        stem: str,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        folder_id = self._ensure_folder()
        existing_id = self._find_existing_upload(backup, folder_id)
        if existing_id:
            _LOGGER.info("Google Drive: Backup '%s' ist bereits vollständig vorhanden.", backup.info.slug)
            return self._file_ref(existing_id, f"{stem}.tar")

        filename = f"{stem}.tar"
        metadata: dict[str, Any] = {
            "name": filename,
            "parents": [folder_id],
            "mimeType": "application/x-tar",
            "description": (
                f"Home Assistant Backup: {backup.info.name[:400]} ({backup.info.date_iso})"
            ),
            "appProperties": {
                "ha_backup_mirror": "1",
                "ha_backup_slug": backup.info.slug,
                "ha_backup_date": backup.info.date_iso,
            },
        }

        for restart in range(3):
            if should_stop is not None and should_stop():
                raise ShutdownRequested("Add-on wird beendet, Google-Drive-Upload abgebrochen.")
            session_url = self._start_upload_session(backup, metadata)
            result = self._upload_chunks(
                session_url=session_url,
                backup=backup,
                should_stop=should_stop,
            )
            if result is not None:
                file_id = result.get("id")
                if not isinstance(file_id, str) or not file_id:
                    raise DestinationError("Google Drive: Upload-Antwort enthält keine Datei-ID.")
                return self._file_ref(file_id, filename)
            _LOGGER.warning(
                "Google Drive: Upload-Session für '%s' abgelaufen; starte neuen Versuch (%s/3).",
                backup.info.slug,
                restart + 1,
            )

        raise DestinationError(
            f"Google Drive: Upload von '{backup.info.slug}' konnte nach mehreren Versuchen nicht abgeschlossen werden."
        )

    def _file_ref(self, file_id: str, filename: str) -> dict[str, Any]:
        return {"kind": "gdrive_file", "file_id": file_id, "name": filename}

    def _start_upload_session(self, backup: DownloadedBackup, metadata: dict[str, Any]) -> str:
        response = self._drive_request(
            "POST",
            f"{self._upload_base}/files",
            params={
                "uploadType": "resumable",
                "supportsAllDrives": "true",
                "fields": "id,name,size,md5Checksum,webViewLink",
            },
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "application/x-tar",
                "X-Upload-Content-Length": str(backup.size),
            },
            data=json.dumps(metadata).encode("utf-8"),
            timeout=(15, 120),
        )
        try:
            if response.status_code not in (200, 201):
                raise DestinationError(
                    f"Google Drive: Upload konnte nicht gestartet werden ({self._error_from_response(response)})."
                )
            location = response.headers.get("Location")
            if not location:
                raise DestinationError("Google Drive: Upload-Start lieferte keinen Location-Header.")
            return location
        finally:
            response.close()

    def _put_chunk(
        self,
        session_url: str,
        *,
        data: bytes,
        offset: int,
        total: int,
    ) -> tuple[str, Any]:
        end = offset + len(data) - 1
        try:
            response = self._drive_request(
                "PUT",
                session_url,
                headers={
                    "Content-Type": "application/x-tar",
                    "Content-Length": str(len(data)),
                    "Content-Range": f"bytes {offset}-{end}/{total}",
                },
                data=data,
                timeout=(15, 600),
            )
        except DestinationError:
            return "transient", None

        try:
            status = response.status_code
            if status == 308:
                new_offset = self._range_next_offset(response.headers.get("Range"))
                # Without a Range header no bytes can be assumed persisted;
                # keep the old offset so the same chunk is sent again.
                return "continue", new_offset if new_offset is not None else offset
            if status in (200, 201):
                try:
                    payload = response.json()
                except ValueError as err:
                    raise DestinationError("Google Drive: Upload-Antwort ist kein gültiges JSON.") from err
                return "done", payload
            if status in (404, 410):
                return "expired", None
            if status == 401:
                raise DestinationError("Google Drive: Anmeldung beim Upload abgelehnt (HTTP 401).")
            if status in (429, 500, 502, 503, 504):
                return "transient", None
            if status == 403:
                raise DestinationError(
                    f"Google Drive: Zugriff beim Upload verweigert ({self._error_from_response(response)}). "
                    "Bitte Drive-API, OAuth-Scope 'drive.file' und Speicherplatz prüfen."
                )
            raise DestinationError(f"Google Drive: Upload-Chunk fehlgeschlagen ({self._error_from_response(response)}).")
        finally:
            response.close()

    @staticmethod
    def _range_next_offset(header_value: str | None) -> int | None:
        # Drive returns e.g. "bytes=0-1048575". Without a Range header nothing
        # was persisted and the caller retries from the current offset.
        if not header_value or "=" not in header_value:
            return None
        spec = header_value.split("=", 1)[1].strip()
        if "-" not in spec:
            return None
        _, last = spec.split("-", 1)
        try:
            return int(last) + 1
        except ValueError:
            return None

    def _query_upload_status(
        self,
        session_url: str,
        *,
        total: int,
    ) -> tuple[str, Any]:
        try:
            response = self._drive_request(
                "PUT",
                session_url,
                headers={
                    "Content-Length": "0",
                    "Content-Range": f"bytes */{total}",
                },
                data=b"",
                timeout=(15, 120),
            )
        except DestinationError:
            return "transient", None
        try:
            status = response.status_code
            if status == 308:
                offset = self._range_next_offset(response.headers.get("Range"))
                # A missing Range header means zero bytes were persisted.
                return "continue", offset if offset is not None else 0
            if status in (200, 201):
                try:
                    return "done", response.json()
                except ValueError as err:
                    raise DestinationError("Google Drive: Statusabfrage lieferte kein gültiges JSON.") from err
            if status in (404, 410):
                return "expired", None
            if status in (429, 500, 502, 503, 504):
                return "transient", None
            raise DestinationError(
                f"Google Drive: Upload-Status konnte nicht ermittelt werden ({self._error_from_response(response)})."
            )
        finally:
            response.close()

    def _upload_chunks(
        self,
        *,
        session_url: str,
        backup: DownloadedBackup,
        should_stop: Callable[[], bool] | None,
    ) -> dict[str, Any] | None:
        offset = 0
        stalls = 0
        with backup.path.open("rb") as handle:
            while offset < backup.size:
                if should_stop is not None and should_stop():
                    raise ShutdownRequested("Add-on wird beendet, Google-Drive-Upload abgebrochen.")
                length = min(self.chunk_size, backup.size - offset)
                handle.seek(offset)
                data = handle.read(length)
                if len(data) != length:
                    raise DestinationError("Google Drive: Lokale Backupdatei endete vor der erwarteten Größe.")
                kind, value = self._put_chunk(
                    session_url,
                    data=data,
                    offset=offset,
                    total=backup.size,
                )
                if kind == "done":
                    return value
                if kind == "expired":
                    return None
                if kind == "continue":
                    new_offset = int(value)
                    if new_offset <= offset:
                        stalls += 1
                        if stalls >= 3:
                            return None
                    else:
                        stalls = 0
                    offset = new_offset
                    continue

                # Transient network/server problem: ask Drive where we stand
                # before uploading more bytes. The upload URL remains valid.
                _LOGGER.debug("Google Drive: transienter Fehler bei Offset %s, frage Status ab.", offset)
                recovered = False
                for wait in (1, 2, 4):
                    time.sleep(wait)
                    status_kind, status_value = self._query_upload_status(
                        session_url, total=backup.size
                    )
                    if status_kind == "done":
                        return status_value
                    if status_kind == "expired":
                        return None
                    if status_kind == "continue":
                        offset = int(status_value)
                        recovered = True
                        break
                if not recovered:
                    stalls += 1
                    if stalls >= 2:
                        return None

        # All bytes sent but no final response was observed. Ask Drive once
        # more; a completed upload should now return 200 with metadata.
        for wait in (1, 2, 4):
            time.sleep(wait)
            kind, value = self._query_upload_status(session_url, total=backup.size)
            if kind == "done":
                return value
            if kind == "expired":
                return None
            if kind == "continue":
                continue
        return None

    # ------------------------------------------------------------------
    # deletion / retention
    # ------------------------------------------------------------------
    def delete(self, remote_ref: dict[str, Any]) -> None:
        file_id = remote_ref.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            raise DestinationError("Google Drive: Remote-Referenz enthält keine Datei-ID.")
        response = self._drive_request(
            "DELETE",
            f"{self._api_base}/files/{quote(file_id, safe='')}",
            params={"supportsAllDrives": "true"},
            timeout=(15, 120),
        )
        try:
            if response.status_code in (200, 202, 204, 404, 410):
                return
            raise DestinationError(
                f"Google Drive: Löschen der alten Kopie fehlgeschlagen ({self._error_from_response(response)})."
            )
        finally:
            response.close()
