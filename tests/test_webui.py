"""Tests for the manual test button / web UI."""

from __future__ import annotations

import hashlib
import queue
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import tests.support  # noqa: F401

from mirror.config import AppConfig, DestinationConfig
from mirror.destinations.base import Destination
from mirror.models import BackupInfo, DownloadedBackup
from mirror.service import MirrorService
from mirror.state import StateDB
from mirror.webui import ControlServer

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def make_backup(slug: str, offset_minutes: int) -> BackupInfo:
    return BackupInfo(
        slug=slug,
        name=f"Backup {slug}",
        date=BASE_TIME + timedelta(minutes=offset_minutes),
        type="full",
        size_mb=1,
        locations=(None,),
    )


class FakeDestination(Destination):
    def __init__(self, config: DestinationConfig) -> None:
        super().__init__(config)
        self.uploads: list[str] = []
        self.deleted: list[dict] = []

    def upload(self, backup: DownloadedBackup, stem: str, *, should_stop=None) -> dict:
        self.uploads.append(backup.info.slug)
        return {"kind": "fake", "slug": backup.info.slug, "path": f"{stem}.tar"}

    def delete(self, remote_ref: dict) -> None:
        self.deleted.append(remote_ref)


class FakeSource:
    def __init__(self, backups: list[BackupInfo]) -> None:
        self.backups = list(backups)

    def list_backups(self) -> list[BackupInfo]:
        return list(self.backups)

    def download_backup(self, info: BackupInfo, target_path: Path, *, should_stop=None) -> DownloadedBackup:
        content = b"content:" + info.slug.encode()
        target_path.write_bytes(content)
        return DownloadedBackup(
            info=info,
            path=target_path,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )


class WebUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_path = Path(self.temp.name)
        self.state = StateDB(self.temp_path / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.dest_config = DestinationConfig(
            name="cloud",
            type="webdav",
            url="https://cloud.example",
            username="u",
            password="p",
            folder="backups",
        )

    def make_service(self, backups: list[BackupInfo], destinations: list[FakeDestination]) -> MirrorService:
        self.source = FakeSource(backups)
        config = AppConfig(
            destinations=tuple(dest.config for dest in destinations),
            delay_minutes=20,
            poll_seconds=30,
            chunk_size_mb=1,
            sync_existing=False,
        )
        service = MirrorService(
            config=config,
            source=self.source,
            destinations=destinations,
            state=self.state,
            work_dir=self.temp_path / "work",
            commands=queue.Queue(),
            wake=threading.Event(),
        )
        return service

    def start_server(self, service: MirrorService) -> str:
        server = ControlServer(service, host="127.0.0.1", port=0)
        server.start()
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.port}/"

    def test_page_contains_manual_button(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0)], [dest])
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        response = session.get(base, timeout=10)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Neuestes Backup jetzt spiegeln", response.text)
        self.assertIn("Jetzt spiegeln", response.text)
        self.assertIn("Ziel löschen", response.text)
        self.assertNotIn("HA-Backup löschen", response.text)
        self.assertNotIn("Aufbewahrung", response.text)

    def test_state_lists_backups_and_destinations(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0), make_backup("two", 5)], [dest])
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        response = session.get(base + "api/state", timeout=10)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([item["slug"] for item in data["backups"]], ["two", "one"])
        self.assertEqual(data["destinations"], [{"key": dest.key, "name": "cloud"}])
        self.assertNotIn("keep_last", data)
        self.assertFalse(data["backups"][0]["eligible"])

    def test_post_mirror_queues_and_mirrors_ignored_old_backup_immediately(self) -> None:
        old = make_backup("old", 0)
        dest = FakeDestination(self.dest_config)
        service = self.make_service([old], [dest])
        # First scan: old backup is ignored and not eligible.
        service.run_once()
        self.assertEqual(dest.uploads, [])
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False

        response = session.post(base + "api/mirror", json={"slug": "old"}, timeout=10)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["queued"])

        # run_once handles the queued manual request immediately (no 20 min wait).
        self.assertTrue(service.run_once())
        self.assertEqual(dest.uploads, ["old"])
        self.assertEqual(self.state.get_delivery("old", dest.key)["status"], "success")
        state = session.get(base + "api/state", timeout=10).json()
        item = next(item for item in state["backups"] if item["slug"] == "old")
        self.assertEqual(item["deliveries"][0]["status"], "success")

    def test_post_mirror_without_slug_mirrors_newest(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("older", 0), make_backup("newest", 5)], [dest])
        service.run_once()
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        response = session.post(base + "api/mirror", json={}, timeout=10)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(service.run_once())
        self.assertEqual(dest.uploads, ["newest"])

    def test_errors_for_unknown_slug_and_missing_destination(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0)], [dest])
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        response = session.post(base + "api/mirror", json={"slug": "nope"}, timeout=10)
        self.assertEqual(response.status_code, 404)

        service_no_dest = self.make_service([make_backup("one", 0)], [])
        base_no_dest = self.start_server(service_no_dest)
        response = session.post(base_no_dest + "api/mirror", json={}, timeout=10)
        self.assertEqual(response.status_code, 409)
        self.assertIn("Keine Ziele", response.json()["error"])

    def test_manual_mirror_again_reuploads_finished_backup(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0)], [dest])
        service.run_once()
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        session.post(base + "api/mirror", json={"slug": "one"}, timeout=10)
        self.assertTrue(service.run_once())
        self.assertEqual(dest.uploads, ["one"])
        session.post(base + "api/mirror", json={"slug": "one"}, timeout=10)
        self.assertTrue(service.run_once())
        self.assertEqual(dest.uploads, ["one", "one"])
        self.assertEqual(self.state.get_delivery("one", dest.key)["status"], "success")

    def test_remote_copy_can_be_deleted_and_reuploaded(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0)], [dest])
        service.run_once()
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        session.post(base + "api/mirror", json={"slug": "one"}, timeout=10)
        service.run_once()
        self.assertEqual(len(dest.uploads), 1)

        response = session.post(
            base + "api/delete-remote",
            json={"slug": "one", "destination_key": dest.key},
            timeout=10,
        )
        self.assertEqual(response.status_code, 202)
        service.run_once()
        self.assertEqual(len(dest.deleted), 1)
        delivery = self.state.get_delivery("one", dest.key)
        self.assertIsNotNone(delivery["pruned_at"])
        state = session.get(base + "api/state", timeout=10).json()
        item = next(item for item in state["backups"] if item["slug"] == "one")
        self.assertIsNotNone(item["deliveries"][0]["pruned_at"])

        # The copy can be mirrored again; the state goes back to pending and then success.
        session.post(base + "api/mirror", json={"slug": "one"}, timeout=10)
        self.assertTrue(service.run_once())
        self.assertEqual(len(dest.uploads), 2)
        self.assertIsNone(self.state.get_delivery("one", dest.key)["pruned_at"])

    def test_invalid_json_is_rejected(self) -> None:
        dest = FakeDestination(self.dest_config)
        service = self.make_service([make_backup("one", 0)], [dest])
        base = self.start_server(service)
        session = requests.Session()
        session.trust_env = False
        response = session.post(base + "api/mirror", data=b"not json", timeout=10)
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
