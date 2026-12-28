"""End-to-end test: Supervisor API -> download -> WebDAV/TUS upload."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

from tests.mock_supervisor import MockSupervisorServer
from tests.mock_webdav import MockWebDAVServer
import tests.support  # noqa: F401

from mirror.config import AppConfig, DestinationConfig
from mirror.destinations.webdav import WebDAVDestination
from mirror.service import MirrorService
from mirror.state import StateDB
from mirror.supervisor import SupervisorClient


class EndToEndTests(unittest.TestCase):
    def test_download_from_supervisor_and_mirror_to_opencloud_style_webdav(self) -> None:
        content = (bytes(range(256)) * (2_000_000 // 256 + 1))[:2_000_000]
        supervisor = MockSupervisorServer()
        self.addCleanup(supervisor.close)
        webdav = MockWebDAVServer(enable_tus=True, username="tester", password="secret")
        self.addCleanup(webdav.close)
        webdav.state.add_dir("/remote.php/dav/files/tester")
        supervisor.state.backups = [
            {
                "slug": "e2e123",
                "name": "Ende zu Ende",
                "date": "2026-01-31T03:00:00.000Z",
                "type": "full",
                "size": 2,
                "location": None,
                "locations": [None],
            }
        ]
        supervisor.state.downloads["e2e123"] = {"default": content}

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        temp_path = Path(temp.name)
        state = StateDB(temp_path / "state.sqlite3")
        self.addCleanup(state.close)

        session = requests.Session()
        session.trust_env = False
        source = SupervisorClient(
            base_url=supervisor.root_url,
            token="test-token",
            session=session,
        )
        dest_config = DestinationConfig(
            name="opencloud",
            type="webdav",
            url=webdav.root_url,
            username="tester",
            password="secret",
            folder="backups",
        )
        destination = WebDAVDestination(dest_config, 1024 * 1024)
        self.addCleanup(destination.close)
        config = AppConfig(
            destinations=(dest_config,),
            delay_minutes=20,
            poll_seconds=30,
            chunk_size_mb=1,
            keep_last=10,
            sync_existing=True,
        )
        service = MirrorService(
            config=config,
            source=source,
            destinations=[destination],
            state=state,
            work_dir=temp_path / "work",
        )

        started = datetime(2026, 1, 31, 3, 20, 0, tzinfo=timezone.utc)
        service.sync_backup_list(source.list_backups(), started)
        self.assertTrue(service.process_next_due(started))

        file_path = "/remote.php/dav/files/tester/backups/20260131-030000_Ende_zu_Ende_e2e123.tar"
        self.assertIn(file_path, webdav.state.files)
        self.assertEqual(webdav.state.files[file_path], content)
        delivery = state.get_delivery("e2e123", dest_config.key)
        self.assertEqual(delivery["status"], "success")
        self.assertEqual(hashlib.sha256(content).hexdigest(), hashlib.sha256(webdav.state.files[file_path]).hexdigest())


if __name__ == "__main__":
    unittest.main()
