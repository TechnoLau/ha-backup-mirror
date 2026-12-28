"""Tests for the Supervisor backup API client."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

from tests.mock_supervisor import MockSupervisorServer
import tests.support  # noqa: F401

from mirror.errors import SupervisorError
from mirror.supervisor import SupervisorClient


class SupervisorClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MockSupervisorServer()
        self.addCleanup(self.server.close)
        session = requests.Session()
        session.trust_env = False
        self.client = SupervisorClient(
            base_url=self.server.root_url,
            token="test-token",
            session=session,
        )
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_lists_backups_and_parses_fields(self) -> None:
        self.server.state.backups = [
            {
                "slug": "abc123",
                "name": "Nachtbackup",
                "date": "2026-01-31T03:00:00.000Z",
                "type": "full",
                "size": 42,
                "location": None,
                "locations": [None, "nas"],
            }
        ]
        backups = self.client.list_backups()
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertEqual(backup.slug, "abc123")
        self.assertEqual(backup.name, "Nachtbackup")
        self.assertEqual(backup.date, datetime(2026, 1, 31, 3, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(backup.size_mb, 42)
        self.assertEqual(backup.locations, (None, "nas"))
        self.assertEqual(backup.remote_stem, "20260131-030000_Nachtbackup_abc123")

    def test_falls_back_to_other_backup_location(self) -> None:
        self.server.state.backups = [
            {
                "slug": "offline",
                "name": "Auf NAS",
                "date": "2026-01-31T03:00:00Z",
                "type": "full",
                "size": 1,
                "location": "offline-mount",
                "locations": ["offline-mount", "nas"],
            }
        ]
        self.server.state.downloads["offline"] = {
            "default": None,  # type: ignore[dict-item]
            "nas": b"backup-bytes",
        }
        backups = self.client.list_backups()
        target = Path(self.temp.name) / "restore.tar"
        downloaded = self.client.download_backup(backups[0], target)
        self.assertEqual(target.read_bytes(), b"backup-bytes")
        self.assertEqual(downloaded.size, len(b"backup-bytes"))
        self.assertEqual(downloaded.sha256, hashlib.sha256(b"backup-bytes").hexdigest())
        locations = [request["query"].get("location", [None])[0] for request in self.server.state.requests]
        self.assertIn("nas", locations)
        self.assertFalse(target.with_name(target.name + ".part").exists())

    def test_deletes_backup(self) -> None:
        self.server.state.backups = [
            {"slug": "abc123", "name": "Nachtbackup", "date": "2026-01-31T03:00:00Z"}
        ]
        self.client.delete_backup("abc123")
        self.assertEqual(self.server.state.deleted, ["abc123"])
        self.assertEqual(self.server.state.backups, [])
        # Deleting an already missing backup is treated as success.
        self.client.delete_backup("abc123")

    def test_reads_and_updates_self_options(self) -> None:
        self.server.state.options = {
            "keep_last": 10,
            "destinations": [{"name": "cloud", "password": "secret"}],
        }
        info = self.client.get_self_info()
        self.assertEqual(info["options"]["keep_last"], 10)
        updated = dict(info["options"])
        updated["keep_last"] = 7
        self.client.update_self_options(updated)
        self.assertEqual(self.server.state.options["keep_last"], 7)
        self.assertEqual(self.server.state.options["destinations"][0]["password"], "secret")

    def test_missing_token_is_rejected(self) -> None:
        with self.assertRaises(SupervisorError):
            SupervisorClient(base_url=self.server.root_url, token="")
        self.client.token = "wrong"
        with self.assertRaises(SupervisorError):
            self.client.list_backups()


if __name__ == "__main__":
    unittest.main()
