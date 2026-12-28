"""Backup discovery, delayed mirroring and retention."""

from __future__ import annotations

import logging
import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .config import AppConfig
from .destinations.base import Destination
from .errors import ShutdownRequested, SupervisorError
from .models import BackupInfo, DownloadedBackup
from .state import (
    StateDB,
    fmt_utc,
    next_retry_time,
    parse_utc,
    utcnow,
)
from .supervisor import SupervisorClient

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManualAction:
    """An action requested from the web UI and processed by the worker thread."""

    action: str
    slug: str | None = None
    destination_key: str | None = None


class MirrorService:
    """Coordinates source detection and all configured destinations."""

    def __init__(
        self,
        config: AppConfig,
        source: SupervisorClient,
        destinations: list[Destination],
        state: StateDB,
        work_dir: Path,
        *,
        should_stop: Callable[[], bool] | None = None,
        commands: queue.Queue[ManualAction | None] | None = None,
        wake: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.source = source
        self.destinations: dict[str, Destination] = {dest.key: dest for dest in destinations}
        self.state = state
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.should_stop = should_stop or (lambda: False)
        self.commands = commands
        self.wake = wake
        self.keep_last = config.keep_last
        self._retention_dirty = False
        self._latest: dict[str, BackupInfo] = {}

    def enqueue_manual(self, slug: str | None = None) -> None:
        """Queue an immediate mirror request (used by the manual test button)."""

        self._enqueue(ManualAction("mirror", slug=slug))

    def enqueue_delete_remote(self, slug: str, destination_key: str) -> None:
        """Queue deletion of one mirrored copy on one destination."""

        self._enqueue(ManualAction("delete_remote", slug=slug, destination_key=destination_key))

    def enqueue_delete_source(self, slug: str) -> None:
        """Queue deletion of a backup in Home Assistant itself."""

        self._enqueue(ManualAction("delete_source", slug=slug))

    def _enqueue(self, action: ManualAction) -> None:
        if self.commands is None:
            raise RuntimeError("Manual actions are not enabled")
        self.commands.put(action)
        if self.wake is not None:
            self.wake.set()

    def set_keep_last(self, value: int) -> None:
        """Persist a new retention count in the add-on options and apply it soon."""

        if value < 0 or value > 1000:
            raise ValueError("keep_last must be between 0 and 1000")
        info = self.source.get_self_info()
        options = info.get("options")
        if not isinstance(options, dict):
            raise SupervisorError("Add-on-Konfiguration konnte nicht gelesen werden.")

        # Refuse to write back a redacted options object: that would wipe
        # destination credentials. Self info should be complete, but this guard
        # makes an unexpected Supervisor change harmless.
        raw_destinations = options.get("destinations")
        if isinstance(raw_destinations, list):
            by_name = {
                raw.get("name"): raw for raw in raw_destinations if isinstance(raw, dict)
            }
            for configured in self.config.destinations:
                saved = by_name.get(configured.name)
                if not isinstance(saved, dict):
                    continue
                for key in ("password", "client_secret", "refresh_token"):
                    original = getattr(configured, key, "")
                    if original and not saved.get(key):
                        raise SupervisorError(
                            "Add-on-Konfiguration wurde aus Sicherheitsgründen nicht geändert: "
                            "Der Supervisor hat Zugangsdaten nicht vollständig zurückgeliefert."
                        )

        updated = dict(options)
        updated["keep_last"] = value
        self.source.update_self_options(updated)
        self.keep_last = value
        self._retention_dirty = True
        if self.wake is not None:
            self.wake.set()
        _LOGGER.info("Aufbewahrung geändert: Es werden %s Kopien pro Ziel behalten.", value)

    # ------------------------------------------------------------------
    # discovery / scheduling
    # ------------------------------------------------------------------
    def sync_backup_list(self, backups: list[BackupInfo], now: datetime) -> None:
        """Merge the Supervisor's current backup list into local state."""

        self._latest = {info.slug: info for info in backups}
        first_scan = not self.state.initialized

        if first_scan:
            for info in backups:
                if self.state.get_backup(info.slug) is None:
                    self.state.create_backup(
                        info,
                        eligible=self.config.sync_existing,
                        due_at=now if self.config.sync_existing else None,
                        now=now,
                    )
                else:
                    # A previous first scan was interrupted. Finish it
                    # idempotently instead of creating duplicate rows.
                    self.state.touch_backup(info, now)
                    if self.config.sync_existing:
                        self.state.enable_backup(info.slug, now)
            self.state.mark_initialized()
            if self.config.sync_existing:
                _LOGGER.info(
                    "Erster Scan: %s vorhandene Backups werden gespiegelt (sync_existing=true).",
                    len(backups),
                )
            else:
                _LOGGER.info(
                    "Erster Scan: %s vorhandene Backups werden ignoriert (sync_existing=false). "
                    "Nur neue Backups werden künftig gespiegelt.",
                    len(backups),
                )
        else:
            for info in backups:
                row = self.state.get_backup(info.slug)
                if row is None:
                    due_at = now + timedelta(minutes=self.config.delay_minutes)
                    self.state.create_backup(info, eligible=True, due_at=due_at, now=now)
                    _LOGGER.info(
                        "Neues Backup erkannt: '%s' (%s). Spiegelung geplant für %s UTC.",
                        info.name,
                        info.slug,
                        fmt_utc(due_at),
                    )
                else:
                    self.state.touch_backup(info, now)

            if self.config.sync_existing:
                enabled = 0
                for info in backups:
                    row = self.state.get_backup(info.slug)
                    if row is not None and not row["eligible"]:
                        self.state.enable_backup(info.slug, now)
                        enabled += 1
                if enabled:
                    _LOGGER.info(
                        "sync_existing ist aktiv: %s bisher ignorierte Backups werden nachgeholt.",
                        enabled,
                    )

        self._ensure_deliveries(now)

    def _ensure_deliveries(self, now: datetime) -> None:
        for row in self.state.list_eligible_backups():
            due_at = parse_utc(row["due_at"]) or now
            for dest in self.destinations.values():
                self.state.create_delivery_if_missing(
                    row["slug"],
                    dest.key,
                    dest.name,
                    due_at,
                )

    # ------------------------------------------------------------------
    # processing
    # ------------------------------------------------------------------
    def process_next_due(self, now: datetime) -> bool:
        """Process at most one due backup. Returns True if work was attempted."""

        keys = list(self.destinations.keys())
        if not keys:
            return False
        row = self.state.find_due_backup(now, keys)
        if row is None:
            return False

        slug = row["slug"]
        info = self._latest.get(slug)
        if info is None:
            date = parse_utc(row["backup_date"]) or now
            info = BackupInfo(
                slug=slug,
                name=row["name"],
                date=date,
                type=row["backup_type"],
                size_mb=row["size_mb"],
                locations=(),
            )
        due_deliveries = self.state.list_due_deliveries(slug, now)
        if not due_deliveries:
            return False

        temp_path = self.work_dir / f"backup-{uuid.uuid4().hex}.tar"
        downloaded: DownloadedBackup | None = None
        try:
            _LOGGER.info(
                "Backup '%s' (%s) hat seine Wartezeit erreicht; lade es vom Supervisor ...",
                info.name,
                slug,
            )
            downloaded = self.source.download_backup(
                info,
                temp_path,
                should_stop=self.should_stop,
            )
            if row["sha256"] and row["sha256"] != downloaded.sha256:
                _LOGGER.warning(
                    "Backup '%s' hat sich seit dem letzten Laden geändert (Prüfsumme). "
                    "Es wird der aktuelle Stand gespiegelt.",
                    slug,
                )
            self.state.set_sha256(slug, downloaded.sha256)
            _LOGGER.info(
                "Backup '%s' geladen: %.1f MiB, SHA256 %s…",
                slug,
                downloaded.size / (1024 * 1024),
                downloaded.sha256[:12],
            )

            for delivery in due_deliveries:
                if self.should_stop():
                    raise ShutdownRequested("Add-on wird beendet, Spiegelung abgebrochen.")
                dest = self.destinations.get(delivery["destination_key"])
                if dest is None:
                    continue
                self._upload_to_destination(
                    dest=dest,
                    delivery=delivery,
                    downloaded=downloaded,
                    stem=row["remote_stem"],
                    now=now,
                )
            return True
        except ShutdownRequested:
            _LOGGER.info("Spiegelung von '%s' wurde wegen Add-on-Stopp unterbrochen.", slug)
            raise
        except SupervisorError as err:
            self._fail_due_deliveries(due_deliveries, error=str(err), now=now)
            _LOGGER.warning("Backup '%s' konnte nicht geladen werden: %s", slug, err)
            return True
        finally:
            temp_path.unlink(missing_ok=True)
            temp_path.with_name(temp_path.name + ".part").unlink(missing_ok=True)

    def _upload_to_destination(
        self,
        *,
        dest: Destination,
        delivery: object,
        downloaded: DownloadedBackup,
        stem: str,
        now: datetime,
    ) -> None:
        slug = downloaded.info.slug
        attempts = int(delivery["attempts"]) + 1
        _LOGGER.info(
            "Spiegle Backup '%s' auf %s ...",
            downloaded.info.name,
            dest.config.safe_description(),
        )
        try:
            remote_ref = dest.upload(downloaded, stem, should_stop=self.should_stop)
        except ShutdownRequested:
            raise
        except Exception as err:  # noqa: BLE001 - a broken target must not stop the others
            message = self._format_error(err)
            retry_at = next_retry_time(now, attempts)
            self.state.mark_failure(
                slug,
                dest.key,
                error=message,
                next_attempt_at=retry_at,
                destination_name=dest.name,
            )
            _LOGGER.warning(
                "Upload auf '%s' fehlgeschlagen (Versuch %s): %s. Neuer Versuch ab %s UTC.",
                dest.name,
                attempts,
                message,
                fmt_utc(retry_at),
            )
            _LOGGER.debug("Details zum Upload-Fehler", exc_info=True)
            return

        self.state.mark_success(
            slug,
            dest.key,
            uploaded_at=now,
            remote_ref=remote_ref,
            destination_name=dest.name,
        )
        _LOGGER.info(
            "Backup '%s' erfolgreich auf '%s' gespiegelt.",
            downloaded.info.name,
            dest.name,
        )
        try:
            self.apply_retention(dest, now)
        except Exception:  # noqa: BLE001 - retention is best effort
            _LOGGER.exception("Aufräumen alter Kopien auf '%s' fehlgeschlagen.", dest.name)

    def _fail_due_deliveries(self, deliveries: list[object], *, error: str, now: datetime) -> None:
        for delivery in deliveries:
            attempts = int(delivery["attempts"]) + 1
            self.state.mark_failure(
                delivery["slug"],
                delivery["destination_key"],
                error=error,
                next_attempt_at=next_retry_time(now, attempts),
                destination_name=delivery["destination_name"],
            )

    @staticmethod
    def _format_error(err: Exception) -> str:
        message = str(err).strip().replace("\n", " ")
        if len(message) > 1500:
            message = message[:1500] + "…"
        if not message:
            message = type(err).__name__
        return message

    # ------------------------------------------------------------------
    # retention
    # ------------------------------------------------------------------
    def apply_retention_all(self, now: datetime) -> None:
        for dest in self.destinations.values():
            try:
                self.apply_retention(dest, now)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Aufräumen auf '%s' fehlgeschlagen.", dest.name)

    def apply_retention(self, dest: Destination, now: datetime) -> None:
        if self.keep_last <= 0:
            return
        rows = self.state.list_unpruned_successes(dest.key)
        for row in rows[self.keep_last :]:
            remote_ref_text = row["remote_ref"]
            try:
                remote_ref = json.loads(remote_ref_text) if remote_ref_text else None
            except ValueError:
                remote_ref = None
            if not isinstance(remote_ref, dict):
                _LOGGER.warning(
                    "Alte Kopie '%s' auf '%s' hat keine gültige Remote-Referenz und wird nicht gelöscht.",
                    row["slug"],
                    dest.name,
                )
                continue
            try:
                dest.delete(remote_ref)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Alte Kopie '%s' auf '%s' konnte nicht gelöscht werden: %s",
                    row["slug"],
                    dest.name,
                    self._format_error(err),
                )
                continue
            self.state.mark_pruned(row["slug"], dest.key, pruned_at=now)
            _LOGGER.info(
                "Alte Kopie '%s' (%s) auf '%s' entfernt (keep_last=%s).",
                row["backup_name"],
                row["slug"],
                dest.name,
                self.keep_last,
            )

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------
    def run(self) -> None:
        _LOGGER.info(
            "Backup Mirror gestartet: %s Ziel(e), Wartezeit %s Minute(n), Chunks %s MiB, "
            "keep_last=%s, sync_existing=%s.",
            len(self.destinations),
            self.config.delay_minutes,
            self.config.chunk_size_mb,
            self.keep_last,
            self.config.sync_existing,
        )
        for dest in self.destinations.values():
            _LOGGER.info("Ziel: %s", dest.config.safe_description())
        if not self.destinations:
            _LOGGER.warning(
                "Keine Ziele konfiguriert. Bitte unter 'Backup-Ziele' mindestens ein Ziel "
                "hinzufügen und das Add-on neu starten."
            )

        # Apply a changed keep_last even if no new backup arrives immediately.
        self.apply_retention_all(utcnow())

        while not self.should_stop():
            try:
                handled_any = self.run_once()
            except ShutdownRequested:
                break
            if not handled_any and not self.should_stop():
                self._sleep(self.config.poll_seconds)

    def run_once(self) -> bool:
        """One poll cycle: sync backup list, handle manual requests, mirror due backups.

        Returns True if at least one backup was processed.
        """

        if self._retention_dirty:
            self._retention_dirty = False
            self.apply_retention_all(utcnow())

        try:
            now = utcnow()
            backups = self.source.list_backups()
            self.sync_backup_list(backups, now)
        except SupervisorError as err:
            _LOGGER.warning("Backup-Liste konnte nicht geladen werden: %s", err)
            return False
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unerwarteter Fehler beim Abgleich der Backup-Liste.")
            return False

        try:
            self._drain_manual_commands(backups)
        except ShutdownRequested:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Fehler bei manueller Aktion.")

        handled_any = False
        try:
            while not self.should_stop():
                handled = self.process_next_due(utcnow())
                if not handled:
                    break
                handled_any = True
        except ShutdownRequested:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unerwarteter Fehler beim Spiegeln eines Backups.")
        return handled_any

    def _drain_manual_commands(self, backups: list[BackupInfo]) -> None:
        if self.commands is None:
            return
        by_slug = {info.slug: info for info in backups}
        handled = False
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                break
            if command is None:
                continue
            now = utcnow()
            try:
                if command.action == "mirror":
                    handled = self._manual_mirror(command, backups, by_slug, now) or handled
                elif command.action == "delete_remote":
                    self._manual_delete_remote(command, now)
                elif command.action == "delete_source":
                    self._manual_delete_source(command)
                else:
                    _LOGGER.warning("Unbekannte manuelle Aktion: %s", command.action)
            except SupervisorError as err:
                _LOGGER.warning("Manuelle Aktion fehlgeschlagen: %s", err)
            except ShutdownRequested:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Manuelle Aktion '%s' fehlgeschlagen.", command.action)
        if handled:
            self._latest = by_slug

    def _manual_mirror(
        self,
        command: ManualAction,
        backups: list[BackupInfo],
        by_slug: dict[str, BackupInfo],
        now: datetime,
    ) -> bool:
        if command.slug is None:
            if not backups:
                _LOGGER.warning("Manueller Test: Es gibt keine Backups zum Spiegeln.")
                return False
            info = max(backups, key=lambda item: item.date)
        else:
            info = by_slug.get(command.slug)
            if info is None:
                _LOGGER.warning("Manueller Test: Backup '%s' existiert nicht (mehr).", command.slug)
                return False

        if self.state.get_backup(info.slug) is None:
            self.state.create_backup(info, eligible=True, due_at=now, now=now)
        else:
            self.state.touch_backup(info, now)
            self.state.force_pending(info.slug, now)
        self.state.make_due(info.slug, now)
        self._ensure_deliveries(now)
        _LOGGER.info(
            "Manueller Test: Backup '%s' (%s) wird sofort neu gespiegelt (Wartezeit übersprungen).",
            info.name,
            info.slug,
        )
        return True

    def _manual_delete_remote(self, command: ManualAction, now: datetime) -> None:
        if not command.slug or not command.destination_key:
            return
        dest = self.destinations.get(command.destination_key)
        if dest is None:
            _LOGGER.warning("Ziel für die zu löschende Kopie ist nicht mehr konfiguriert.")
            return
        delivery = self.state.get_delivery(command.slug, command.destination_key)
        if delivery is None or delivery["status"] != "success" or delivery["pruned_at"]:
            _LOGGER.warning("Keine löschbare Zielkopie für Backup '%s' auf '%s'.", command.slug, dest.name)
            return
        try:
            remote_ref = json.loads(delivery["remote_ref"]) if delivery["remote_ref"] else None
        except ValueError:
            remote_ref = None
        if not isinstance(remote_ref, dict):
            _LOGGER.warning("Zielkopie für Backup '%s' hat keine gültige Referenz.", command.slug)
            return
        dest.delete(remote_ref)
        self.state.mark_pruned(command.slug, command.destination_key, pruned_at=now)
        _LOGGER.info("Zielkopie von Backup '%s' auf '%s' wurde manuell gelöscht.", command.slug, dest.name)

    def _manual_delete_source(self, command: ManualAction) -> None:
        if not command.slug:
            return
        self.source.delete_backup(command.slug)
        self.state.disable_backup(command.slug)
        _LOGGER.info("Backup '%s' wurde aus Home Assistant gelöscht.", command.slug)

    def _sleep(self, seconds: int) -> None:
        end = time.monotonic() + max(1, seconds)
        while time.monotonic() < end and not self.should_stop():
            if self.wake is not None and self.wake.is_set():
                self.wake.clear()
                return
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))
