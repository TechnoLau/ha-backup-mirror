"""Integration tests for the Google Drive destination against a local mock."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

from tests.mock_gdrive import MockGDriveServer
import tests.support  # noqa: F401

from mirror.config import DestinationConfig
from mirror.destinations.gdrive import GDriveDestination
from mirror.models import BackupInfo, DownloadedBackup


class GDriveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work_dir = Path(self.temp.name)
        self.info = BackupInfo(
            slug="drive123",
            name="Nachtbackup",
            date=datetime(2026, 1, 31, 3, 0, 0, tzinfo=timezone.utc),
            type="full",
            size_mb=3,
            locations=(None,),
        )
        self.content = (bytes(range(256)) * (2_500_000 // 256 + 1))[:2_500_000]
        self.stem = self.info.remote_stem

    def make_backup(self) -> DownloadedBackup:
        path = self.work_dir / f"backup-{self.info.slug}.tar"
        path.write_bytes(self.content)
        return DownloadedBackup(
            info=self.info,
            path=path,
            size=len(self.content),
            sha256=hashlib.sha256(self.content).hexdigest(),
        )

    def make_destination(self, server: MockGDriveServer) -> GDriveDestination:
        config = DestinationConfig(
            name="mock-drive",
            type="gdrive",
            client_id="client-id",
            client_secret="client-secret",
            refresh_token="refresh-token",
            folder="backups",
        )
        session = requests.Session()
        session.trust_env = False
        destination = GDriveDestination(
            config,
            1024 * 1024,
            session=session,
            token_url=server.token_url,
            api_base=server.api_base,
            upload_base=server.upload_base,
        )
        self.addCleanup(destination.close)
        return destination

    def test_creates_backups_folder_and_resumable_single_file(self) -> None:
        server = MockGDriveServer()
        self.addCleanup(server.close)
        # One interrupted chunk request: the client must ask for the stored
        # offset and retry instead of losing the upload session.
        server.state.fail_upload_once = True
        destination = self.make_destination(server)
        backup = self.make_backup()

        remote_ref = destination.upload(backup, self.stem)

        self.assertEqual(remote_ref["kind"], "gdrive_file")
        self.assertEqual(remote_ref["name"], f"{self.stem}.tar")
        self.assertEqual(len(server.state.files), 1)
        file_id = remote_ref["file_id"]
        remote_file = server.state.files[file_id]
        self.assertEqual(remote_file["content"], self.content)
        self.assertEqual(remote_file["name"], f"{self.stem}.tar")
        self.assertEqual(remote_file["appProperties"]["ha_backup_slug"], "drive123")
        self.assertEqual(remote_file["appProperties"]["ha_backup_mirror"], "1")
        self.assertEqual(server.state.folder_creates, 1)
        self.assertEqual(server.state.token_calls, 1)
        folder = next(iter(server.state.folders.values()))
        self.assertEqual(folder["name"], "backups")
        self.assertEqual(folder["parents"], ["root"])
        self.assertEqual(remote_file["parents"], [folder["id"]])
        self.assertLessEqual(server.max_upload_chunk(), 1024 * 1024)

        # A second attempt must detect the file via appProperties and not
        # create a duplicate.
        creates_before = server.state.file_creates
        sessions_before = len(server.state.sessions)
        second_ref = destination.upload(backup, self.stem)
        self.assertEqual(second_ref, remote_ref)
        self.assertEqual(server.state.file_creates, creates_before)
        self.assertEqual(len(server.state.sessions), sessions_before)

        destination.delete(remote_ref)
        self.assertNotIn(file_id, server.state.files)

    def test_reuses_existing_backups_folder(self) -> None:
        server = MockGDriveServer()
        self.addCleanup(server.close)
        server.state.folders["existing-folder"] = {
            "id": "existing-folder",
            "name": "backups",
            "parents": ["root"],
        }
        destination = self.make_destination(server)
        remote_ref = destination.upload(self.make_backup(), self.stem)

        self.assertEqual(server.state.folder_creates, 0)
        self.assertEqual(server.state.files[remote_ref["file_id"]]["parents"], ["existing-folder"])


if __name__ == "__main__":
    unittest.main()
