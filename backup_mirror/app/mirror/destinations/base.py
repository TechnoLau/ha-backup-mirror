"""Destination interface for mirrored backups."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

from ..config import DestinationConfig
from ..models import DownloadedBackup


class Destination(ABC):
    """A remote storage target."""

    def __init__(self, config: DestinationConfig) -> None:
        self.config = config
        self.key = config.key
        self.name = config.name

    @abstractmethod
    def upload(
        self,
        backup: DownloadedBackup,
        stem: str,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Upload one backup and return a JSON-serialisable remote reference."""

    @abstractmethod
    def delete(self, remote_ref: dict[str, Any]) -> None:
        """Delete a previously uploaded copy.

        Implementations must only delete objects that were created by this
        add-on and must treat an already missing object as success.
        """

    def close(self) -> None:
        """Release resources (connections)."""
