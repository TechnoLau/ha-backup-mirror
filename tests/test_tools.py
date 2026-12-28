"""Tests for the helper tools (OAuth URL and WebDAV restore)."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from tests.mock_webdav import MockWebDAVServer
import tests.support  # noqa: F401

from mirror.config import DestinationConfig
from mirror.destinations.webdav import WebDAVDestination
from mirror.models import BackupInfo, DownloadedBackup
from tools.google_oauth import SCOPE, _pkce_pair, build_auth_url
from tools.restore_from_webdav import WebDAV


class OAuthHelperTests(unittest.TestCase):
    def test_auth_url_contains_pkce_and_offline_scope(self) -> None:
        verifier, challenge = _pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotEqual(verifier, challenge)
        url = build_auth_url(
            client_id="client-id",
            redirect_uri="http://127.0.0.1:8765/",
            state="state-value",
            code_challenge=challenge,
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["client_id"], ["client-id"])
        self.assertEqual(query["scope"], [SCOPE])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["prompt"], ["consent"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["code_challenge"], [challenge])
        self.assertEqual(query["state"], ["state-value"])


class RestoreToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work_dir = Path(self.temp.name)
        self.info = BackupInfo(
            slug="restore123",
            name="Restore Test",
            date=datetime(2026, 1, 31, 3, 0, 0, tzinfo=timezone.utc),
            type="full",
            size_mb=1,
            locations=(None,),
        )
        self.content = (bytes(range(256)) * (1_200_000 // 256 + 1))[:1_200_000]
        self.stem = self.info.remote_stem

    def upload_backup(self, server: MockWebDAVServer, *, tus: bool) -> None:
        config = DestinationConfig(
            name="mock",
            type="webdav",
            url=f"{server.root_url}/dav/",
            username="alice",
            password="secret",
            folder="backups",
        )
        destination = WebDAVDestination(config, 512 * 1024)
        try:
            path = self.work_dir / "source.tar"
            path.write_bytes(self.content)
            backup = DownloadedBackup(
                info=self.info,
                path=path,
                size=len(self.content),
                sha256=hashlib.sha256(self.content).hexdigest(),
            )
            destination.upload(backup, self.stem)
        finally:
            destination.close()

    def restore_client(self, server: MockWebDAVServer) -> WebDAV:
        client = WebDAV(
            f"{server.root_url}/dav/",
            username="alice",
            password="secret",
            verify_tls=True,
        )
        self.addCleanup(client.close)
        return client

    def test_lists_and_reassembles_chunk_snapshot(self) -> None:
        server = MockWebDAVServer(enable_tus=False)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        self.upload_backup(server, tus=False)

        client = self.restore_client(server)
        self.assertEqual(client.resolve_base(), f"{server.root_url}/dav/")
        entries = client.list_folder("backups")
        self.assertEqual([entry["name"] for entry in entries], [self.stem])
        self.assertTrue(entries[0]["is_dir"])

        output = self.work_dir / "restored.tar"
        client.download("backups", self.stem, output)
        self.assertEqual(output.read_bytes(), self.content)
        self.assertFalse(output.with_name(output.name + ".part").exists())

    def test_downloads_single_tar_snapshot(self) -> None:
        server = MockWebDAVServer(enable_tus=True)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        self.upload_backup(server, tus=True)

        client = self.restore_client(server)
        entries = client.list_folder("backups")
        self.assertEqual([entry["name"] for entry in entries], [f"{self.stem}.tar"])
        self.assertFalse(entries[0]["is_dir"])

        output = self.work_dir / "restored.tar"
        client.download("backups", self.stem, output)
        self.assertEqual(output.read_bytes(), self.content)


if __name__ == "__main__":
    unittest.main()
