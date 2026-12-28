"""Domain models shared by the Backup Mirror add-on."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .naming import snapshot_stem


@dataclass(frozen=True)
class BackupInfo:
    """A backup as reported by the Home Assistant Supervisor API."""

    slug: str
    name: str
    date: datetime
    type: str | None = None
    size_mb: int | None = None
    locations: tuple[str | None, ...] = field(default_factory=tuple)

    @property
    def date_iso(self) -> str:
        """Stable UTC timestamp used in the state database."""
        return self.date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def remote_stem(self) -> str:
        """Human-readable, stable name for the mirrored snapshot."""
        return snapshot_stem(self.date, self.name, self.slug)


@dataclass(frozen=True)
class DownloadedBackup:
    """A backup downloaded to the add-on's temporary directory."""

    info: BackupInfo
    path: Path
    size: int
    sha256: str
