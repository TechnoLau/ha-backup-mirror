"""Backup discovery, delayed mirroring and deletion mirroring."""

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
from typing import Any, Callable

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
        self._latest: dict[str, BackupInfo] = {}
        self._missing_seen: dict[str, int] = {}

    def enqueue_manual(self, slug: str | None = None) -> None:
        """Queue an immediate mirror request (used by the manual test button)."""

        self._enqueue(ManualAction("mirror", slug=slug))

    def enqueue_delete_remote(self, slug: str, destination_key: str) -> None:
        """Queue deletion of one mirrored copy on one destination."""

        self._enqueue(ManualAction("delete_remote", slug=slug, destination_key=destination_key))

    def _enqueue(self, action: ManualAction) -> None:
        if self.commands is None:
            raise RuntimeError("Manual actions are not enabled")
        self.commands.put(action)
        if self.wake is not None:
            self.wake.set()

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
    # main loop
    # ------------------------------------------------------------------
    def run(self) -> None:
        _LOGGER.info(
            "Backup Mirror gestartet: %s Ziel(e), Wartezeit %s Minute(n), Chunks %s MiB, "
            "sync_existing=%s.",
            len(self.destinations),
            self.config.delay_minutes,
            self.config.chunk_size_mb,
            self.config.sync_existing,
        )
        for dest in self.destinations.values():
            _LOGGER.info("Ziel: %s", dest.config.safe_description())
        if not self.destinations:
            _LOGGER.warning(
                "Keine Ziele konfiguriert. Bitte unter 'Backup-Ziele' mindestens ein Ziel "
                "hinzufügen und das Add-on neu starten."
            )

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

        try:
            now = utcnow()
            backups = self.source.list_backups()
            self.sync_backup_list(backups, now)
            self._reconcile_deleted_sources(backups, now)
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

    def _reconcile_deleted_sources(self, backups: list[BackupInfo], now: datetime) -> None:
        """Mirror deletions from Home Assistant to the configured targets.

        A backup has to be absent for two consecutive successful backup-list
        polls before its remote copies are removed. This avoids deleting
        remote copies because of a short-lived API/list glitch.
        """

        current = {info.slug for info in backups}
        for slug in list(self._missing_seen):
            if slug in current:
                del self._missing_seen[slug]

        for row in self.state.list_backups():
            slug = row["slug"]
            if slug in current:
                continue
            deliveries = self.state.deliveries_for_slug(slug)
            configured = [
                delivery
                for delivery in deliveries
                if delivery["destination_key"] in self.destinations
            ]
            work = [
                delivery
                for delivery in configured
                if (delivery["status"] == "success" and not delivery["pruned_at"])
                or delivery["status"] == "pending"
            ]
            if not work:
                self._missing_seen.pop(slug, None)
                continue

            seen = self._missing_seen.get(slug, 0) + 1
            self._missing_seen[slug] = seen
            if seen < 2:
                _LOGGER.info(
                    "Backup '%s' fehlt in der Home-Assistant-Liste; prüfe Löschung erneut beim nächsten Abgleich.",
                    slug,
                )
                continue

            clean = True
            for delivery in work:
                destination = self.destinations[delivery["destination_key"]]
                if delivery["status"] == "success":
                    if not self._delete_remote_copy(
                        slug,
                        delivery,
                        now,
                        reason="wegen Löschung in Home Assistant",
                    ):
                        clean = False
                    continue

                # Pending upload: no new upload should start because the source
                # is gone. If an old copy is still referenced, remove it too.
                remote_ref = self._parse_ref(delivery["remote_ref"])
                if remote_ref is not None:
                    try:
                        destination.delete(remote_ref)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning(
                            "Alte Zielkopie von Backup '%s' auf '%s' konnte nicht gelöscht werden: %s",
                            slug,
                            destination.name,
                            self._format_error(err),
                        )
                        clean = False
                        continue
                self.state.remove_delivery(slug, delivery["destination_key"])

            self.state.disable_backup(slug)
            if clean:
                self._missing_seen.pop(slug, None)
                _LOGGER.info(
                    "Backup '%s' wurde in Home Assistant gelöscht; Zielkopien wurden entfernt.",
                    slug,
                )

    @staticmethod
    def _parse_ref(remote_ref_text: str | None) -> dict | None:
        if not remote_ref_text:
            return None
        try:
            remote_ref = json.loads(remote_ref_text)
        except ValueError:
            return None
        return remote_ref if isinstance(remote_ref, dict) else None

    def _delete_remote_copy(
        self,
        slug: str,
        delivery: Any,
        now: datetime,
        *,
        reason: str,
    ) -> bool:
        destination = self.destinations.get(delivery["destination_key"])
        if destination is None:
            return False
        remote_ref = self._parse_ref(delivery["remote_ref"])
        if remote_ref is None:
            _LOGGER.warning(
                "Zielkopie von Backup '%s' auf '%s' hat keine gültige Referenz.",
                slug,
                destination.name,
            )
            return False
        try:
            destination.delete(remote_ref)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Zielkopie von Backup '%s' auf '%s' konnte nicht gelöscht werden: %s",
                slug,
                destination.name,
                self._format_error(err),
            )
            return False
        self.state.mark_pruned(slug, delivery["destination_key"], pruned_at=now)
        _LOGGER.info(
            "Zielkopie von Backup '%s' auf '%s' wurde %s gelöscht.",
            slug,
            destination.name,
            reason,
        )
        return True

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
        self._delete_remote_copy(command.slug, delivery, now, reason="manuell")

    def _sleep(self, seconds: int) -> None:
        end = time.monotonic() + max(1, seconds)
        while time.monotonic() < end and not self.should_stop():
            if self.wake is not None and self.wake.is_set():
                self.wake.clear()
                return
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))
