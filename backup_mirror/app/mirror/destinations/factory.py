"""Destination factory."""

from __future__ import annotations

from ..config import AppConfig, DestinationConfig
from .base import Destination
from .gdrive import GDriveDestination
from .webdav import WebDAVDestination


def make_destination(config: DestinationConfig, chunk_size: int) -> Destination:
    if config.type == "webdav":
        return WebDAVDestination(config, chunk_size)
    if config.type == "gdrive":
        return GDriveDestination(config, chunk_size)
    raise ValueError(f"Unbekannter Zieltyp: {config.type}")


def make_destinations(app_config: AppConfig) -> list[Destination]:
    return [make_destination(dest, app_config.chunk_size_bytes) for dest in app_config.destinations]
