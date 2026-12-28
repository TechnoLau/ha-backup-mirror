"""File and snapshot naming helpers."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone

# Characters that are troublesome on Windows, macOS or in URLs. Linux could
# store more, but mirrored backups should be easy to download everywhere.
_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WHITESPACE = re.compile(r"\s+")
_REPEATED_UNDERSCORE = re.compile(r"_+")


def clean_component(value: str, *, max_length: int = 60, fallback: str = "backup") -> str:
    """Return a readable, filesystem-safe single path component.

    Unicode is preserved (so German names stay readable); only characters that
    are invalid on common filesystems, control characters and path separators
    are replaced. Leading/trailing dots and spaces are removed so that no
    hidden files or Windows-invalid names are produced.
    """

    value = unicodedata.normalize("NFC", value or "")
    value = _UNSAFE.sub("_", value)
    value = _WHITESPACE.sub("_", value.strip())
    value = _REPEATED_UNDERSCORE.sub("_", value)
    value = value.strip(" ._")
    if not value:
        return fallback
    # Truncate by characters, not bytes. Add-on destinations all support
    # Unicode file names; keeping the limit conservative avoids PATH_MAX issues.
    value = value[:max_length].rstrip(" ._")
    return value or fallback


def clean_slug(value: str) -> str:
    """Return a conservative component for a Supervisor backup slug."""

    value = unicodedata.normalize("NFKC", value or "")
    value = _UNSAFE.sub("_", value)
    value = _WHITESPACE.sub("_", value.strip())
    value = _REPEATED_UNDERSCORE.sub("_", value).strip("._")
    return value[:80] or "backup"


def snapshot_stem(backup_date: datetime, name: str, slug: str) -> str:
    """Build the remote snapshot name.

    Example: ``20260131-030000_Nachtbackup_ab12cd34``. The slug makes the name
    unique, the date and the readable backup name make the remote directory
    easy to understand for a human.
    """

    if backup_date.tzinfo is None:
        backup_date = backup_date.replace(tzinfo=timezone.utc)
    date_part = backup_date.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name_part = clean_component(name, max_length=55, fallback="backup")
    slug_part = clean_slug(slug)
    return f"{date_part}_{name_part}_{slug_part}"
