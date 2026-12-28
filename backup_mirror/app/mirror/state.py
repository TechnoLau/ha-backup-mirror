"""Persistent state for discovered backups and mirror deliveries."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import BackupInfo


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def fmt_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class StateDB:
    """SQLite state. A single add-on process owns this database."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._upgrade()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _upgrade(self) -> None:
        with self._transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS backups (
                    slug TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    backup_date TEXT NOT NULL,
                    size_mb INTEGER,
                    backup_type TEXT,
                    remote_stem TEXT NOT NULL,
                    sha256 TEXT,
                    eligible INTEGER NOT NULL DEFAULT 0,
                    discovered_at TEXT NOT NULL,
                    due_at TEXT,
                    last_seen_at TEXT
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    slug TEXT NOT NULL,
                    destination_key TEXT NOT NULL,
                    destination_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    uploaded_at TEXT,
                    remote_ref TEXT,
                    last_error TEXT,
                    pruned_at TEXT,
                    PRIMARY KEY (slug, destination_key),
                    FOREIGN KEY (slug) REFERENCES backups(slug) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_deliveries_due
                    ON deliveries (status, next_attempt_at);
                CREATE INDEX IF NOT EXISTS idx_deliveries_destination
                    ON deliveries (destination_key, status);
                """
            )

    # ------------------------------------------------------------------
    # meta
    # ------------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    @property
    def initialized(self) -> bool:
        return self.get_meta("initialized") == "1"

    def mark_initialized(self) -> None:
        self.set_meta("initialized", "1")

    # ------------------------------------------------------------------
    # backups
    # ------------------------------------------------------------------
    def get_backup(self, slug: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM backups WHERE slug = ?", (slug,)).fetchone()

    def create_backup(
        self,
        info: BackupInfo,
        *,
        eligible: bool,
        due_at: datetime | None,
        now: datetime,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO backups(
                    slug, name, backup_date, size_mb, backup_type, remote_stem,
                    eligible, discovered_at, due_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    info.slug,
                    info.name,
                    info.date_iso,
                    info.size_mb,
                    info.type,
                    info.remote_stem,
                    1 if eligible else 0,
                    fmt_utc(now),
                    fmt_utc(due_at),
                    fmt_utc(now),
                ),
            )

    def touch_backup(self, info: BackupInfo, now: datetime) -> None:
        """Refresh metadata for an already known backup, keeping its schedule."""

        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE backups
                   SET name = ?, backup_date = ?, size_mb = ?, backup_type = ?,
                       last_seen_at = ?
                 WHERE slug = ?
                """,
                (
                    info.name,
                    info.date_iso,
                    info.size_mb,
                    info.type,
                    fmt_utc(now),
                    info.slug,
                ),
            )

    def enable_backup(self, slug: str, now: datetime) -> None:
        """Make a previously ignored (pre-existing) backup eligible now."""

        with self._transaction() as conn:
            conn.execute(
                "UPDATE backups SET eligible = 1, due_at = ? WHERE slug = ? AND eligible = 0",
                (fmt_utc(now), slug),
            )

    def make_due(self, slug: str, now: datetime) -> None:
        """Manually schedule a backup immediately, even if it was ignored or in backoff."""

        with self._transaction() as conn:
            conn.execute(
                "UPDATE backups SET eligible = 1, due_at = ? WHERE slug = ?",
                (fmt_utc(now), slug),
            )
            conn.execute(
                "UPDATE deliveries SET next_attempt_at = ? WHERE slug = ? AND status = 'pending'",
                (fmt_utc(now), slug),
            )

    def force_pending(self, slug: str, now: datetime) -> None:
        """Reset all destination copies of a backup to pending for a manual re-run."""

        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE deliveries
                   SET status = 'pending',
                       next_attempt_at = ?,
                       last_error = NULL,
                       pruned_at = NULL
                 WHERE slug = ?
                """,
                (fmt_utc(now), slug),
            )

    def disable_backup(self, slug: str) -> None:
        """Stop automatic mirroring for a backup whose source was deleted."""

        with self._transaction() as conn:
            conn.execute(
                "UPDATE backups SET eligible = 0, due_at = NULL WHERE slug = ?",
                (slug,),
            )

    def deliveries_for_slug(self, slug: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM deliveries WHERE slug = ? ORDER BY destination_name ASC",
                    (slug,),
                ).fetchall()
            )

    def set_sha256(self, slug: str, sha256: str) -> None:
        with self._transaction() as conn:
            conn.execute("UPDATE backups SET sha256 = ? WHERE slug = ?", (sha256, slug))

    def list_eligible_backups(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM backups WHERE eligible = 1 ORDER BY backup_date ASC, slug ASC"
                ).fetchall()
            )

    def list_backups(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM backups ORDER BY backup_date ASC, slug ASC"
                ).fetchall()
            )

    # ------------------------------------------------------------------
    # deliveries
    # ------------------------------------------------------------------
    def create_delivery_if_missing(
        self,
        slug: str,
        destination_key: str,
        destination_name: str,
        next_attempt_at: datetime | None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO deliveries(
                    slug, destination_key, destination_name, status, next_attempt_at
                ) VALUES (?, ?, ?, 'pending', ?)
                """,
                (slug, destination_key, destination_name, fmt_utc(next_attempt_at)),
            )

    def get_delivery(self, slug: str, destination_key: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM deliveries WHERE slug = ? AND destination_key = ?",
                (slug, destination_key),
            ).fetchone()

    def list_due_deliveries(self, slug: str, now: datetime) -> list[sqlite3.Row]:
        now_s = fmt_utc(now)
        with self._lock:
            return list(
                self._conn.execute(
                    """
                    SELECT * FROM deliveries
                     WHERE slug = ?
                       AND status = 'pending'
                       AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                     ORDER BY destination_name ASC
                    """,
                    (slug, now_s),
                ).fetchall()
            )

    def find_due_backup(self, now: datetime, destination_keys: list[str]) -> sqlite3.Row | None:
        """Oldest eligible backup that has at least one configured delivery due."""

        if not destination_keys:
            return None
        now_s = fmt_utc(now)
        placeholders = ",".join("?" for _ in destination_keys)
        with self._lock:
            return self._conn.execute(
                f"""
                SELECT b.*
                  FROM backups b
                 WHERE b.eligible = 1
                   AND b.due_at IS NOT NULL
                   AND b.due_at <= ?
                   AND EXISTS (
                       SELECT 1 FROM deliveries d
                        WHERE d.slug = b.slug
                          AND d.destination_key IN ({placeholders})
                          AND d.status = 'pending'
                          AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
                   )
                 ORDER BY b.due_at ASC, b.backup_date ASC, b.slug ASC
                 LIMIT 1
                """,
                (now_s, *destination_keys, now_s),
            ).fetchone()

    def mark_success(
        self,
        slug: str,
        destination_key: str,
        *,
        uploaded_at: datetime,
        remote_ref: dict[str, Any],
        destination_name: str,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE deliveries
                   SET status = 'success',
                       uploaded_at = ?,
                       remote_ref = ?,
                       next_attempt_at = NULL,
                       last_error = NULL,
                       destination_name = ?,
                       pruned_at = NULL
                 WHERE slug = ? AND destination_key = ?
                """,
                (fmt_utc(uploaded_at), json.dumps(remote_ref, sort_keys=True), destination_name, slug, destination_key),
            )

    def mark_failure(
        self,
        slug: str,
        destination_key: str,
        *,
        error: str,
        next_attempt_at: datetime,
        destination_name: str,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE deliveries
                   SET attempts = attempts + 1,
                       next_attempt_at = ?,
                       last_error = ?,
                       destination_name = ?
                 WHERE slug = ? AND destination_key = ? AND status = 'pending'
                """,
                (fmt_utc(next_attempt_at), error[:2000], destination_name, slug, destination_key),
            )

    def list_unpruned_successes(self, destination_key: str) -> list[sqlite3.Row]:
        """Newest first, used for retention."""

        with self._lock:
            return list(
                self._conn.execute(
                    """
                    SELECT d.*, b.backup_date, b.name AS backup_name
                      FROM deliveries d
                      JOIN backups b ON b.slug = d.slug
                     WHERE d.destination_key = ?
                       AND d.status = 'success'
                       AND d.pruned_at IS NULL
                     ORDER BY b.backup_date DESC, d.uploaded_at DESC
                    """,
                    (destination_key,),
                ).fetchall()
            )

    def mark_pruned(self, slug: str, destination_key: str, *, pruned_at: datetime) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE deliveries
                   SET pruned_at = ?
                 WHERE slug = ? AND destination_key = ? AND status = 'success'
                """,
                (fmt_utc(pruned_at), slug, destination_key),
            )

    def count_pending_delivery(self, slug: str, destination_key: str) -> int:
        row = self.get_delivery(slug, destination_key)
        return 1 if row and row["status"] == "pending" else 0


def next_retry_time(now: datetime, attempts: int) -> datetime:
    """Exponential backoff: 1 min, 2 min, 4 min ... capped at one hour."""

    delay_seconds = min(3600, 60 * (2 ** max(0, attempts - 1)))
    return now + timedelta(seconds=delay_seconds)
