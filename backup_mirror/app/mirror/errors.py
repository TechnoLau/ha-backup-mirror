"""Exceptions used by the Backup Mirror add-on."""

from __future__ import annotations


class BackupMirrorError(Exception):
    """Base class for expected errors."""


class ConfigError(BackupMirrorError):
    """The add-on configuration is invalid."""


class SupervisorError(BackupMirrorError):
    """The Supervisor backup API could not be reached or returned invalid data."""


class DestinationError(BackupMirrorError):
    """A destination rejected or could not complete an operation."""


class ShutdownRequested(BackupMirrorError):
    """The add-on received a stop signal while copying a backup."""
