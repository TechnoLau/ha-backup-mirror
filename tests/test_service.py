"""Tests for the scheduler, state database and deletion mirroring."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import tests.support  # noqa: F401

from mirror.config import AppConfig, DestinationConfig
from mirror.destinations.base import Destination
from mirror.errors import DestinationError
from mirror.models import BackupInfo, DownloadedBackup
from mirror.service import MirrorService
from mirror.state import StateDB, next_retry_time, parse_utc

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def make_backup(slug: str, offset_minutes: int, name: str | None = None) -> BackupInfo:
    return BackupInfo(
        slug=slug,
        name=name or f"Backup {slug}",
        date=BASE_TIME + timedelta(minutes=offset_minutes),
        type="full",
        size_mb=1,
        locations=(None,),
    )


def make_dest_config(name: str, url: str) -> DestinationConfig:
    return DestinationConfig(
        name=name,
        type="webdav",
        url=url,
        username="tester",
        password="secret",
        folder="backups",
    )


class FakeDestination(Destination):
    def __init__(self, config: DestinationConfig, fail_remaining: int = 0) -> None:
        super().__init__(config)
        self.fail_remaining = fail_remaining
        self.uploads: list[tuple[str, str]] = []
        self.deleted: list[dict] = []

    def upload(self, backup: DownloadedBackup, stem: str, *, should_stop=None) -> dict:
        self.uploads.append((backup.info.slug, stem))
        if self.fail_remaining:
            self.fail_remaining -= 1
            raise DestinationError("simulierter Zielfehler")
        return {"kind": "fake", "slug": backup.info.slug, "stem": stem}

    def delete(self, remote_ref: dict) -> None:
        self.deleted.append(remote_ref)


class FakeSource:
    def __init__(self, backups: list[BackupInfo]) -> None:
        self.backups = list(backups)
        self.download_count = 0

    def list_backups(self) -> list[BackupInfo]:
        return list(self.backups)

    def download_backup(self, info: BackupInfo, target_path: Path, *, should_stop=None) -> DownloadedBackup:
        self.download_count += 1
        content = f"backup-content:{info.slug}".encode("utf-8") * 100
        target_path.write_bytes(content)
        return DownloadedBackup(
            info=info,
            path=target_path,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.work_dir = self.tmp_path / "work"
        self.state = StateDB(self.tmp_path / "state.sqlite3")
        self.addCleanup(self.state.close)

    def build(
        self,
        destinations: list[FakeDestination],
        *,
        sync_existing: bool = False,
        delay_minutes: int = 20,
    ) -> MirrorService:
        configs = tuple(dest.config for dest in destinations)
        config = AppConfig(
            destinations=configs,
            delay_minutes=delay_minutes,
            poll_seconds=30,
            chunk_size_mb=1,
            sync_existing=sync_existing,
        )
        return MirrorService(
            config=config,
            source=self.source,
            destinations=destinations,
            state=self.state,
            work_dir=self.work_dir,
        )

    def test_initial_scan_ignores_existing_and_waits_for_new(self) -> None:
        old = make_backup("old", -30)
        self.source = FakeSource([old])
        dest = FakeDestination(make_dest_config("cloud", "https://cloud.example"))
        service = self.build([dest], sync_existing=False, delay_minutes=20)

        start = BASE_TIME
        service.sync_backup_list([old], start)
        self.assertTrue(self.state.initialized)
        self.assertIsNone(self.state.get_delivery("old", dest.key))
        self.assertFalse(service.process_next_due(start + timedelta(hours=1)))
        self.assertEqual(dest.uploads, [])

        new = make_backup("new", 60)
        self.source.backups = [old, new]
        detected = start + timedelta(minutes=60)
        service.sync_backup_list([old, new], detected)
        row = self.state.get_backup("new")
        self.assertIsNotNone(row)
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(parse_utc(row["due_at"]), detected + timedelta(minutes=20))
        self.assertFalse(service.process_next_due(detected + timedelta(minutes=19, seconds=59)))
        self.assertTrue(service.process_next_due(detected + timedelta(minutes=20)))
        self.assertEqual([upload[0] for upload in dest.uploads], ["new"])
        self.assertEqual(self.source.download_count, 1)
        self.assertEqual(list(self.work_dir.glob("backup-*")), [])
        delivery = self.state.get_delivery("new", dest.key)
        self.assertEqual(delivery["status"], "success")
        self.assertIsNotNone(delivery["remote_ref"])

    def test_sync_existing_uploads_immediately(self) -> None:
        old = make_backup("old", -30)
        self.source = FakeSource([old])
        dest = FakeDestination(make_dest_config("cloud", "https://cloud.example"))
        service = self.build([dest], sync_existing=True)
        service.sync_backup_list([old], BASE_TIME)
        self.assertTrue(service.process_next_due(BASE_TIME))
        self.assertEqual([upload[0] for upload in dest.uploads], ["old"])

    def test_enabling_sync_existing_later_backfills(self) -> None:
        old = make_backup("old", -30)
        self.source = FakeSource([old])
        dest = FakeDestination(make_dest_config("cloud", "https://cloud.example"))

        service_off = self.build([dest], sync_existing=False)
        service_off.sync_backup_list([old], BASE_TIME)
        self.assertEqual(dest.uploads, [])

        service_on = self.build([dest], sync_existing=True)
        service_on.sync_backup_list([old], BASE_TIME + timedelta(minutes=1))
        self.assertTrue(service_on.process_next_due(BASE_TIME + timedelta(minutes=1)))
        self.assertEqual([upload[0] for upload in dest.uploads], ["old"])

    def test_one_failing_target_does_not_block_other(self) -> None:
        backup = make_backup("one", 0)
        self.source = FakeSource([backup])
        bad = FakeDestination(make_dest_config("bad", "https://bad.example"), fail_remaining=1)
        good = FakeDestination(make_dest_config("good", "https://good.example"))
        service = self.build([bad, good], sync_existing=True)
        now = BASE_TIME
        service.sync_backup_list([backup], now)

        self.assertTrue(service.process_next_due(now))
        self.assertEqual(len(bad.uploads), 1)
        self.assertEqual(len(good.uploads), 1)
        self.assertEqual(self.source.download_count, 1)
        self.assertEqual(self.state.get_delivery("one", bad.key)["status"], "pending")
        self.assertEqual(self.state.get_delivery("one", good.key)["status"], "success")
        self.assertEqual(self.state.get_delivery("one", bad.key)["attempts"], 1)

        # The failed delivery is in backoff; the successful one must not be uploaded again.
        self.assertFalse(service.process_next_due(now + timedelta(seconds=30)))
        self.assertTrue(service.process_next_due(now + timedelta(minutes=1, seconds=1)))
        self.assertEqual(len(good.uploads), 1)
        self.assertEqual(len(bad.uploads), 2)
        self.assertEqual(self.state.get_delivery("one", bad.key)["status"], "success")
        self.assertEqual(self.source.download_count, 2)

    def test_source_deletion_is_mirrored_after_confirmation(self) -> None:
        backups = [make_backup("one", 0), make_backup("two", 10)]
        self.source = FakeSource(backups)
        dest = FakeDestination(make_dest_config("cloud", "https://cloud.example"))
        service = self.build([dest], sync_existing=True)
        service.sync_backup_list(backups, BASE_TIME)
        self.assertTrue(service.process_next_due(BASE_TIME))
        self.assertTrue(service.process_next_due(BASE_TIME))
        self.assertEqual([upload[0] for upload in dest.uploads], ["one", "two"])
        self.assertEqual(dest.deleted, [])

        # Simulate Home Assistant deleting an old backup. Two successful
        # backup-list polls are required before the remote copy is removed.
        self.source.backups = [backups[1]]
        service.run_once()
        self.assertEqual(dest.deleted, [])
        self.assertIsNone(self.state.get_delivery("one", dest.key)["pruned_at"])
        service.run_once()
        self.assertEqual(len(dest.deleted), 1)
        self.assertEqual(len(dest.deleted[0]), 3)  # the fake reference has 3 keys
        self.assertIsNotNone(self.state.get_delivery("one", dest.key)["pruned_at"])
        # The still-existing backup was not deleted.
        self.assertIsNone(self.state.get_delivery("two", dest.key)["pruned_at"])

    def test_failed_upload_is_retried_with_backoff(self) -> None:
        backup = make_backup("retry", 0)
        self.source = FakeSource([backup])
        dest = FakeDestination(make_dest_config("cloud", "https://cloud.example"), fail_remaining=2)
        service = self.build([dest], sync_existing=True)
        now = BASE_TIME
        service.sync_backup_list([backup], now)

        service.process_next_due(now)
        delivery = self.state.get_delivery("retry", dest.key)
        self.assertEqual(delivery["attempts"], 1)
        first_retry = parse_utc(delivery["next_attempt_at"])
        self.assertEqual(first_retry, now + timedelta(seconds=60))

        service.process_next_due(first_retry)
        delivery = self.state.get_delivery("retry", dest.key)
        self.assertEqual(delivery["attempts"], 2)
        second_retry = parse_utc(delivery["next_attempt_at"])
        self.assertEqual(second_retry, first_retry + timedelta(seconds=120))

        service.process_next_due(second_retry)
        self.assertEqual(self.state.get_delivery("retry", dest.key)["status"], "success")


class StateTests(unittest.TestCase):
    def test_backoff_caps_at_one_hour(self) -> None:
        self.assertEqual(next_retry_time(BASE_TIME, 1), BASE_TIME + timedelta(seconds=60))
        self.assertEqual(next_retry_time(BASE_TIME, 2), BASE_TIME + timedelta(seconds=120))
        self.assertEqual(next_retry_time(BASE_TIME, 20), BASE_TIME + timedelta(seconds=3600))

    def test_state_persists_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            first = StateDB(path)
            info = make_backup("persist", 0)
            first.create_backup(info, eligible=True, due_at=BASE_TIME, now=BASE_TIME)
            first.create_delivery_if_missing("persist", "key", "name", BASE_TIME)
            first.mark_success(
                "persist",
                "key",
                uploaded_at=BASE_TIME,
                remote_ref={"kind": "fake"},
                destination_name="name",
            )
            first.close()

            second = StateDB(path)
            try:
                row = second.get_backup("persist")
                self.assertEqual(row["slug"], "persist")
                self.assertEqual(second.get_delivery("persist", "key")["status"], "success")
            finally:
                second.close()


if __name__ == "__main__":
    unittest.main()
