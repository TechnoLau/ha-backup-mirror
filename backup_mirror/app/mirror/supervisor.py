"""Small client for the Supervisor backup API."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import requests

from .errors import ShutdownRequested, SupervisorError
from .models import BackupInfo, DownloadedBackup

SUPERVISOR_URL_DEFAULT = "http://supervisor"


class SupervisorClient:
    """Read-only access to Home Assistant backups.

    The add-on declares ``hassio_api: true`` and ``hassio_role: backup``. No
    user token or HA password is needed; the Supervisor injects
    ``SUPERVISOR_TOKEN`` into the add-on container.
    """

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("SUPERVISOR_URL") or SUPERVISOR_URL_DEFAULT).rstrip("/")
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        if not self.token:
            raise SupervisorError("SUPERVISOR_TOKEN ist nicht gesetzt. Läuft das Add-on unter Home Assistant?")
        self._session = session or requests.Session()
        if session is None:
            self._session.trust_env = False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def list_backups(self) -> list[BackupInfo]:
        try:
            response = self._session.get(
                f"{self.base_url}/backups",
                headers=self._headers(),
                timeout=(15, 60),
            )
        except requests.RequestException as err:
            raise SupervisorError(f"Supervisor-Backup-API nicht erreichbar: {type(err).__name__}") from err

        if response.status_code in (401, 403):
            raise SupervisorError(
                "Der Supervisor hat den Zugriff auf die Backup-API verweigert (HTTP "
                f"{response.status_code}). Benötigt werden hassio_api: true und hassio_role: backup."
            )
        if response.status_code != 200:
            raise SupervisorError(
                f"Supervisor-Backup-API lieferte unerwarteten Status HTTP {response.status_code}."
            )

        try:
            payload = response.json()
        except ValueError as err:
            raise SupervisorError("Supervisor-Backup-API lieferte kein gültiges JSON.") from err

        # Supervisor normally returns {"backups": [...]}. Accept a "data"
        # envelope as well, which some proxied API variants use.
        if isinstance(payload, dict) and "backups" not in payload and isinstance(payload.get("data"), dict):
            payload = payload["data"]
        raw_backups = payload.get("backups") if isinstance(payload, dict) else None
        if not isinstance(raw_backups, list):
            raise SupervisorError("Supervisor-Backup-API lieferte keine Backup-Liste.")

        backups: list[BackupInfo] = []
        for raw in raw_backups:
            try:
                backups.append(self._parse_backup(raw))
            except (KeyError, TypeError, ValueError) as err:
                raise SupervisorError(f"Ungültiger Backup-Eintrag vom Supervisor: {err}") from err
        return backups

    @staticmethod
    def _parse_date(value: object) -> datetime:
        if not isinstance(value, str) or not value:
            raise ValueError("Backup ohne Datum")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _parse_backup(cls, raw: object) -> BackupInfo:
        if not isinstance(raw, dict):
            raise TypeError("Backup-Eintrag ist kein Objekt")
        slug = raw.get("slug")
        if not isinstance(slug, str) or not slug:
            raise ValueError("Backup ohne slug")
        name = raw.get("name") if isinstance(raw.get("name"), str) else slug
        size_mb = raw.get("size") if isinstance(raw.get("size"), int) and not isinstance(raw.get("size"), bool) else None
        backup_type = raw.get("type") if isinstance(raw.get("type"), str) else None

        locations: list[str | None] = []
        raw_locations = raw.get("locations")
        if isinstance(raw_locations, list):
            for loc in raw_locations:
                if loc is None or isinstance(loc, str):
                    if loc not in locations:
                        locations.append(loc)
        primary_location = raw.get("location")
        if primary_location is None or isinstance(primary_location, str):
            if primary_location not in locations:
                locations.insert(0, primary_location)

        return BackupInfo(
            slug=slug,
            name=name or slug,
            date=cls._parse_date(raw.get("date")),
            type=backup_type,
            size_mb=size_mb,
            locations=tuple(locations),
        )

    def download_backup(
        self,
        info: BackupInfo,
        target_path: Path,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadedBackup:
        """Download the backup tar, trying the primary and other locations."""

        target_path.parent.mkdir(parents=True, exist_ok=True)
        slug_quoted = quote(info.slug, safe="")
        url = f"{self.base_url}/backups/{slug_quoted}/download"

        candidates: list[dict[str, str] | None] = [None]
        for loc in info.locations:
            candidate = {"location": "" if loc is None else loc}
            if candidate not in candidates:
                candidates.append(candidate)

        last_error = "Unbekannter Fehler"
        for params in candidates:
            try:
                response = self._session.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Accept": "application/x-tar, application/octet-stream",
                    },
                    params=params,
                    stream=True,
                    timeout=(15, 600),
                )
            except requests.RequestException as err:
                raise SupervisorError(
                    f"Backup '{info.slug}' konnte nicht vom Supervisor geladen werden: {type(err).__name__}"
                ) from err

            try:
                if response.status_code == 200:
                    return self._stream_to_file(
                        response=response,
                        info=info,
                        target_path=target_path,
                        should_stop=should_stop,
                    )
                if response.status_code in (400, 404):
                    # A backup can live on a backup mount. If the primary
                    # location is offline, try the other locations reported by
                    # the API before giving up.
                    last_error = f"HTTP {response.status_code} für Speicherort {params!r}"
                    continue
                if response.status_code in (401, 403):
                    raise SupervisorError(
                        f"Supervisor verweigert den Backup-Download (HTTP {response.status_code})."
                    )
                raise SupervisorError(
                    f"Supervisor-Backup-Download für '{info.slug}' lieferte HTTP {response.status_code}."
                )
            finally:
                response.close()

        raise SupervisorError(f"Backup '{info.slug}' ist über keinen Speicherort abrufbar ({last_error}).")

    def delete_backup(self, slug: str) -> None:
        """Delete a backup from Home Assistant."""

        try:
            response = self._session.delete(
                f"{self.base_url}/backups/{quote(slug, safe='')}",
                headers=self._headers(),
                timeout=(15, 120),
            )
        except requests.RequestException as err:
            raise SupervisorError(f"Backup '{slug}' konnte nicht gelöscht werden: {type(err).__name__}") from err
        try:
            if response.status_code in (200, 202, 204, 404, 410):
                return
            if response.status_code in (401, 403):
                raise SupervisorError(
                    f"Supervisor verweigert das Löschen von Backup '{slug}' (HTTP {response.status_code})."
                )
            raise SupervisorError(
                f"Backup '{slug}' konnte nicht gelöscht werden (HTTP {response.status_code})."
            )
        finally:
            response.close()

    def get_self_info(self) -> dict:
        """Return this add-on's Supervisor info, including its complete options."""

        try:
            response = self._session.get(
                f"{self.base_url}/addons/self/info",
                headers=self._headers(),
                timeout=(15, 60),
            )
        except requests.RequestException as err:
            raise SupervisorError(f"Add-on-Info konnte nicht geladen werden: {type(err).__name__}") from err
        try:
            if response.status_code in (401, 403):
                raise SupervisorError(
                    f"Supervisor verweigert den Zugriff auf die eigene Add-on-Konfiguration (HTTP {response.status_code})."
                )
            if response.status_code != 200:
                raise SupervisorError(
                    f"Add-on-Info lieferte HTTP {response.status_code}."
                )
            try:
                payload = response.json()
            except ValueError as err:
                raise SupervisorError("Add-on-Info lieferte kein gültiges JSON.") from err
            if not isinstance(payload, dict):
                raise SupervisorError("Add-on-Info hat ein unerwartetes Format.")
            return payload
        finally:
            response.close()

    def update_self_options(self, options: dict) -> None:
        """Persist options for this add-on via the Supervisor."""

        try:
            response = self._session.post(
                f"{self.base_url}/addons/self/options",
                headers=self._headers(),
                json={"options": options},
                timeout=(15, 60),
            )
        except requests.RequestException as err:
            raise SupervisorError(
                f"Add-on-Konfiguration konnte nicht gespeichert werden: {type(err).__name__}"
            ) from err
        try:
            if response.status_code in (200, 201, 204):
                return
            if response.status_code in (401, 403):
                raise SupervisorError(
                    f"Supervisor verweigert das Speichern der Add-on-Konfiguration (HTTP {response.status_code})."
                )
            raise SupervisorError(
                f"Add-on-Konfiguration konnte nicht gespeichert werden (HTTP {response.status_code})."
            )
        finally:
            response.close()

    @staticmethod
    def _stream_to_file(
        *,
        response: requests.Response,
        info: BackupInfo,
        target_path: Path,
        should_stop: Callable[[], bool] | None,
    ) -> DownloadedBackup:
        hasher = hashlib.sha256()
        size = 0
        expected_length: int | None = None
        raw_length = response.headers.get("Content-Length")
        if raw_length and raw_length.isdigit():
            expected_length = int(raw_length)

        tmp_path = target_path.with_name(target_path.name + ".part")
        try:
            with tmp_path.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if should_stop is not None and should_stop():
                        raise ShutdownRequested("Add-on wird beendet, Download abgebrochen.")
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
                    if expected_length is not None and size > expected_length:
                        raise SupervisorError("Backup-Download ist größer als die angekündigte Dateigröße.")
            if expected_length is not None and size != expected_length:
                raise SupervisorError(
                    f"Backup-Download unvollständig: {size} von {expected_length} Bytes erhalten."
                )
            if size == 0:
                raise SupervisorError("Backup-Download lieferte eine leere Datei.")
            tmp_path.replace(target_path)
        except requests.RequestException as err:
            tmp_path.unlink(missing_ok=True)
            raise SupervisorError(f"Backup-Download abgebrochen: {type(err).__name__}") from err
        except OSError as err:
            tmp_path.unlink(missing_ok=True)
            raise SupervisorError(f"Backup konnte nicht lokal gespeichert werden: {err}") from err
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return DownloadedBackup(info=info, path=target_path, size=size, sha256=hasher.hexdigest())
