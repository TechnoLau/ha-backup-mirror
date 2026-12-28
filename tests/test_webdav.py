"""Integration tests for the WebDAV/OpenCloud destination against a local mock server."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.mock_webdav import MockWebDAVServer
import tests.support  # noqa: F401

from mirror.config import DestinationConfig
from mirror.destinations.webdav import WebDAVDestination
from mirror.models import BackupInfo, DownloadedBackup


class WebDAVTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work_dir = Path(self.temp.name)
        self.info = BackupInfo(
            slug="abc123",
            name="Nachtbackup",
            date=datetime(2026, 1, 31, 3, 0, 0, tzinfo=timezone.utc),
            type="full",
            size_mb=3,
            locations=(None,),
        )
        self.content = (bytes(range(256)) * (2_500_000 // 256 + 1))[:2_500_000]
        self.stem = self.info.remote_stem

    def make_backup(self, size: int | None = None) -> DownloadedBackup:
        size = size or len(self.content)
        content = self.content[:size]
        path = self.work_dir / f"backup-{self.info.slug}.tar"
        path.write_bytes(content)
        return DownloadedBackup(
            info=self.info,
            path=path,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )

    def make_destination(
        self,
        server: MockWebDAVServer,
        *,
        url: str | None = None,
        chunk_size: int = 1024 * 1024,
        folder: str = "backups",
    ) -> WebDAVDestination:
        config = DestinationConfig(
            name="mock-webdav",
            type="webdav",
            url=url or f"{server.root_url}/dav/",
            username="alice",
            password="secret",
            folder=folder,
            verify_tls=True,
        )
        destination = WebDAVDestination(config, chunk_size)
        self.addCleanup(destination.close)
        return destination

    def test_auto_detects_opencloud_style_path_and_uploads_chunks(self) -> None:
        server = MockWebDAVServer(enable_tus=False)
        self.addCleanup(server.close)
        server.state.add_dir("/remote.php/dav/files/alice")
        destination = self.make_destination(server, url=server.root_url)

        backup = self.make_backup()
        remote_ref = destination.upload(backup, self.stem)

        self.assertEqual(remote_ref["kind"], "webdav_chunks")
        self.assertEqual(remote_ref["path"], f"backups/{self.stem}")
        base = f"/remote.php/dav/files/alice/backups/{self.stem}/"
        manifest_path = base + "manifest.json"
        self.assertIn(manifest_path, server.state.files)
        manifest = json.loads(server.state.files[manifest_path].decode("utf-8"))
        self.assertEqual(manifest["slug"], "abc123")
        self.assertEqual(manifest["size"], len(self.content))
        self.assertEqual(manifest["sha256"], backup.sha256)
        self.assertEqual(len(manifest["chunks"]), 3)

        reconstructed = b"".join(
            server.state.files[base + chunk["name"]] for chunk in manifest["chunks"]
        )
        self.assertEqual(reconstructed, self.content)
        for chunk in manifest["chunks"]:
            self.assertEqual(len(server.state.files[base + chunk["name"]]), chunk["size"])
            self.assertEqual(
                hashlib.sha256(server.state.files[base + chunk["name"]]).hexdigest(),
                chunk["sha256"],
            )
        self.assertLessEqual(server.max_request_length(("PUT",)), 1024 * 1024)

        destination.delete(remote_ref)
        self.assertNotIn(manifest_path, server.state.files)
        self.assertFalse(any(path.startswith(base) for path in server.state.files))
        self.assertNotIn(base.rstrip("/"), server.state.dirs)
        self.assertIn("/remote.php/dav/files/alice", server.state.dirs)

    def test_tus_uploads_single_tar_file(self) -> None:
        server = MockWebDAVServer(enable_tus=True)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        # Simulate one interrupted TUS request (e.g. Cloudflare/network error).
        # The destination must query the real offset and continue instead of
        # sending duplicate bytes.
        server.state.fail_patch_once = True
        destination = self.make_destination(server)

        backup = self.make_backup()
        remote_ref = destination.upload(backup, self.stem)

        self.assertEqual(remote_ref["kind"], "webdav_file")
        self.assertEqual(remote_ref["path"], f"backups/{self.stem}.tar")
        file_path = f"/dav/backups/{self.stem}.tar"
        self.assertIn(file_path, server.state.files)
        self.assertEqual(server.state.files[file_path], self.content)
        self.assertFalse(any("part-00000" in path for path in server.state.files))
        self.assertLessEqual(server.max_request_length(("PATCH",)), 1024 * 1024)

        destination.delete(remote_ref)
        self.assertNotIn(file_path, server.state.files)

    def test_resumes_chunk_upload_without_resending_complete_chunks(self) -> None:
        server = MockWebDAVServer(enable_tus=False)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        snapshot_dir = f"/dav/backups/{self.stem}"
        server.state.add_dir(snapshot_dir)
        chunk_size = 1024 * 1024
        server.state.files[snapshot_dir + "/part-00000.bin"] = self.content[:chunk_size]
        destination = self.make_destination(server, chunk_size=chunk_size)

        backup = self.make_backup()
        remote_ref = destination.upload(backup, self.stem)
        self.assertEqual(remote_ref["kind"], "webdav_chunks")

        puts = [
            request["path"]
            for request in server.state.requests
            if request["method"] == "PUT" and request["path"].endswith("part-00000.bin")
        ]
        self.assertEqual(puts, [])
        manifest = json.loads(server.state.files[snapshot_dir + "/manifest.json"].decode("utf-8"))
        self.assertEqual(len(manifest["chunks"]), 3)

    def test_writes_directly_into_url_folder_by_default(self) -> None:
        server = MockWebDAVServer(enable_tus=False)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        destination = self.make_destination(server, folder="")

        backup = self.make_backup()
        remote_ref = destination.upload(backup, self.stem)
        self.assertEqual(remote_ref["kind"], "webdav_chunks")
        self.assertEqual(remote_ref["path"], self.stem)
        manifest = server.state.files[f"/dav/{self.stem}/manifest.json"]
        self.assertEqual(json.loads(manifest)["slug"], "abc123")
        self.assertFalse(any("backups" in path for path in server.state.files))

    def test_tus_writes_single_file_directly_into_url_folder(self) -> None:
        server = MockWebDAVServer(enable_tus=True)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        destination = self.make_destination(server, folder="")

        backup = self.make_backup()
        remote_ref = destination.upload(backup, self.stem)
        self.assertEqual(remote_ref["kind"], "webdav_file")
        self.assertEqual(remote_ref["path"], f"{self.stem}.tar")
        self.assertIn(f"/dav/{self.stem}.tar", server.state.files)
        self.assertFalse(any("backups" in path for path in server.state.files))

    def test_second_upload_of_same_snapshot_is_idempotent(self) -> None:
        server = MockWebDAVServer(enable_tus=True)
        self.addCleanup(server.close)
        server.state.add_dir("/dav")
        destination = self.make_destination(server)
        backup = self.make_backup()

        first = destination.upload(backup, self.stem)
        patches_after_first = sum(1 for r in server.state.requests if r["method"] == "PATCH")
        second = destination.upload(backup, self.stem)

        self.assertEqual(first, second)
        self.assertEqual(
            sum(1 for r in server.state.requests if r["method"] == "PATCH"),
            patches_after_first,
        )


if __name__ == "__main__":
    unittest.main()
