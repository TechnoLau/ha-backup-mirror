"""Add-on configuration loading and validation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import ConfigError

DEFAULT_FOLDER = "backups"
DEFAULT_DELAY_MINUTES = 20
DEFAULT_POLL_SECONDS = 30
DEFAULT_CHUNK_SIZE_MB = 8
DEFAULT_KEEP_LAST = 10
DEFAULT_LOG_LEVEL = "info"


def normalize_webdav_base_url(value: str) -> str:
    """Normalise a WebDAV URL without performing any network request."""

    raw = (value or "").strip()
    if not raw:
        raise ConfigError("WebDAV-Ziel: 'url' fehlt.")
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https"):
        raise ConfigError("WebDAV-Ziel: Die URL muss mit http:// oder https:// beginnen.")
    if not parts.hostname:
        raise ConfigError("WebDAV-Ziel: Die URL enthält keinen Hostnamen.")
    if parts.username is not None or parts.password is not None:
        raise ConfigError(
            "WebDAV-Ziel: Zugangsdaten bitte in 'username' und 'password' eintragen, nicht in der URL."
        )
    # Keep userinfo out of the canonical URL. It must never end up in logs or
    # state keys.
    netloc = parts.netloc.rsplit("@", 1)[-1].lower()
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def normalize_webdav_folder(value: str | None) -> str:
    """Normalise an optional subfolder relative to the WebDAV base URL.

    An empty value means: write directly into the folder addressed by the
    WebDAV URL. Only Google Drive always gets its own "backups" folder.
    """

    raw = (value or "").replace("\\", "/").strip()
    parts = [part.strip() for part in raw.split("/") if part.strip()]
    if not parts:
        return ""
    for part in parts:
        if part in (".", ".."):
            raise ConfigError("WebDAV-Ziel: Der Ordner darf keine '.', '..' oder '#' Segmente enthalten.")
        if len(part) > 200:
            raise ConfigError("WebDAV-Ziel: Ein Ordner-Segment ist zu lang.")
    return "/".join(parts)


def normalize_gdrive_folder(value: str | None) -> str:
    """Google Drive folders are a single name, not a nested path."""

    raw = (value or DEFAULT_FOLDER).strip()
    if not raw:
        return DEFAULT_FOLDER
    if "/" in raw or "\\" in raw:
        raise ConfigError("Google-Drive-Ziel: 'folder' muss ein einzelner Ordnername sein.")
    if raw in (".", "..") or any(ord(ch) < 32 for ch in raw):
        raise ConfigError("Google-Drive-Ziel: Ungültiger Ordnername.")
    if len(raw) > 200:
        raise ConfigError("Google-Drive-Ziel: Der Ordnername ist zu lang.")
    return raw


def _webdav_key_parts(url: str, username: str, folder: str) -> tuple[str, ...]:
    return ("webdav", normalize_webdav_base_url(url), username, folder)


@dataclass(frozen=True)
class DestinationConfig:
    """One configured mirror target."""

    name: str
    type: str
    url: str = ""
    username: str = ""
    password: str = field(default="", repr=False)
    folder: str = ""
    verify_tls: bool = True
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    key: str = field(init=False)

    def __post_init__(self) -> None:
        if self.type == "webdav":
            material = "\n".join(_webdav_key_parts(self.url, self.username, self.folder))
        elif self.type == "gdrive":
            # The OAuth client ID distinguishes different Google Cloud projects
            # / accounts that happen to use the same folder name.
            material = "\n".join(("gdrive", self.client_id, self.folder))
        else:  # defensive; validated before construction
            raise ConfigError(f"Unbekannter Zieltyp: {self.type}")
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
        object.__setattr__(self, "key", f"{self.type}-{digest}")

    @property
    def is_webdav(self) -> bool:
        return self.type == "webdav"

    def safe_description(self) -> str:
        """A description safe for logs (never contains credentials)."""

        if self.is_webdav:
            if self.folder:
                where = f", Unterordner '{self.folder}'"
            else:
                where = ", direkt im Ordner der WebDAV-URL"
            return f"WebDAV '{self.name}' ({self.url}{where})"
        return f"Google Drive '{self.name}' (Ordner '{self.folder}')"


@dataclass(frozen=True)
class AppConfig:
    """Validated add-on options."""

    destinations: tuple[DestinationConfig, ...] = ()
    delay_minutes: int = DEFAULT_DELAY_MINUTES
    poll_seconds: int = DEFAULT_POLL_SECONDS
    chunk_size_mb: int = DEFAULT_CHUNK_SIZE_MB
    keep_last: int = DEFAULT_KEEP_LAST
    sync_existing: bool = False
    log_level: str = DEFAULT_LOG_LEVEL

    @property
    def chunk_size_bytes(self) -> int:
        return self.chunk_size_mb * 1024 * 1024


def _as_int(data: dict[str, Any], key: str, default: int, minimum: int, maximum: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"'{key}' muss eine ganze Zahl sein.")
    if value < minimum or value > maximum:
        raise ConfigError(f"'{key}' muss zwischen {minimum} und {maximum} liegen.")
    return value


def _as_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"'{key}' muss true oder false sein.")
    return value


def _nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} fehlt oder ist leer.")
    return value.strip()


def config_from_dict(data: dict[str, Any]) -> AppConfig:
    """Validate the add-on's options.json payload."""

    if not isinstance(data, dict):
        raise ConfigError("Die Add-on-Konfiguration muss ein JSON-Objekt sein.")

    delay_minutes = _as_int(data, "delay_minutes", DEFAULT_DELAY_MINUTES, 0, 1440)
    poll_seconds = _as_int(data, "poll_seconds", DEFAULT_POLL_SECONDS, 10, 3600)
    chunk_size_mb = _as_int(data, "chunk_size_mb", DEFAULT_CHUNK_SIZE_MB, 1, 64)
    keep_last = _as_int(data, "keep_last", DEFAULT_KEEP_LAST, 0, 1000)
    sync_existing = _as_bool(data, "sync_existing", False)
    log_level = data.get("log_level", DEFAULT_LOG_LEVEL)
    if log_level not in ("debug", "info", "warning", "error"):
        raise ConfigError("'log_level' muss debug, info, warning oder error sein.")

    raw_destinations = data.get("destinations", [])
    if raw_destinations is None:
        raw_destinations = []
    if not isinstance(raw_destinations, list):
        raise ConfigError("'destinations' muss eine Liste sein.")

    destinations: list[DestinationConfig] = []
    seen_names: set[str] = set()
    seen_keys: set[str] = set()

    for index, raw in enumerate(raw_destinations, start=1):
        label = f"Ziel #{index}"
        if not isinstance(raw, dict):
            raise ConfigError(f"{label} muss ein Objekt sein.")
        name = _nonempty_str(raw.get("name"), f"{label}: 'name'")
        dest_type = _nonempty_str(raw.get("type"), f"{label} ({name}): 'type'")
        if dest_type not in ("webdav", "gdrive"):
            raise ConfigError(f"{label} ({name}): 'type' muss 'webdav' oder 'gdrive' sein.")
        if name.casefold() in seen_names:
            raise ConfigError(f"Der Zielname '{name}' wurde mehrfach verwendet.")
        seen_names.add(name.casefold())

        if dest_type == "webdav":
            dest = DestinationConfig(
                name=name,
                type="webdav",
                url=normalize_webdav_base_url(_nonempty_str(raw.get("url"), f"{label} ({name}): 'url'")),
                username=raw.get("username", "") if isinstance(raw.get("username", ""), str) else "",
                password=raw.get("password", "") if isinstance(raw.get("password", ""), str) else "",
                folder=normalize_webdav_folder(raw.get("folder") if isinstance(raw.get("folder"), str) else None),
                verify_tls=_as_bool(raw, "verify_tls", True),
            )
        else:
            dest = DestinationConfig(
                name=name,
                type="gdrive",
                folder=normalize_gdrive_folder(raw.get("folder") if isinstance(raw.get("folder"), str) else None),
                client_id=_nonempty_str(raw.get("client_id"), f"{label} ({name}): 'client_id'"),
                client_secret=_nonempty_str(raw.get("client_secret"), f"{label} ({name}): 'client_secret'"),
                refresh_token=_nonempty_str(raw.get("refresh_token"), f"{label} ({name}): 'refresh_token'"),
            )

        if dest.key in seen_keys:
            raise ConfigError(
                f"Ziel '{name}' verweist auf dasselbe Speicherziel wie ein anderes Ziel. "
                "Bitte unterschiedliche Ordner oder URLs verwenden."
            )
        seen_keys.add(dest.key)
        destinations.append(dest)

    return AppConfig(
        destinations=tuple(destinations),
        delay_minutes=delay_minutes,
        poll_seconds=poll_seconds,
        chunk_size_mb=chunk_size_mb,
        keep_last=keep_last,
        sync_existing=sync_existing,
        log_level=log_level,
    )


def load_config(path: str | Path = "/data/options.json") -> AppConfig:
    """Read and validate the Supervisor-generated options file."""

    config_path = Path(path)
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as err:
        raise ConfigError(f"Konfigurationsdatei {config_path} kann nicht gelesen werden: {err}") from err
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ConfigError(f"Konfigurationsdatei {config_path} enthält kein gültiges JSON: {err}") from err
    return config_from_dict(data)
