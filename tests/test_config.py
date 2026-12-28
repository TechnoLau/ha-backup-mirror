"""Unit tests for configuration validation and naming."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import tests.support  # noqa: F401

from mirror.config import (
    ConfigError,
    config_from_dict,
    load_config,
    normalize_gdrive_folder,
    normalize_webdav_base_url,
    normalize_webdav_folder,
)
from mirror.naming import clean_component, clean_slug, snapshot_stem


class ConfigTests(unittest.TestCase):
    def base_data(self) -> dict:
        return {
            "destinations": [
                {
                    "name": "opencloud",
                    "type": "webdav",
                    "url": "cloud.example.com",
                    "username": "alice",
                    "password": "app-token",
                },
                {
                    "name": "drive",
                    "type": "gdrive",
                    "client_id": "client-id",
                    "client_secret": "client-secret",
                    "refresh_token": "refresh-token",
                },
            ],
            "delay_minutes": 20,
            "poll_seconds": 30,
            "chunk_size_mb": 8,
            "keep_last": 10,
            "sync_existing": False,
            "log_level": "info",
        }

    def test_defaults_and_normalisation(self) -> None:
        config = config_from_dict(self.base_data())
        self.assertEqual(config.delay_minutes, 20)
        self.assertEqual(config.chunk_size_mb, 8)
        self.assertEqual(config.chunk_size_bytes, 8 * 1024 * 1024)
        self.assertEqual(len(config.destinations), 2)

        webdav = config.destinations[0]
        self.assertEqual(webdav.type, "webdav")
        self.assertEqual(webdav.url, "https://cloud.example.com/")
        self.assertEqual(webdav.folder, "")
        self.assertEqual(webdav.verify_tls, True)

        drive = config.destinations[1]
        self.assertEqual(drive.type, "gdrive")
        self.assertEqual(drive.folder, "backups")
        self.assertNotIn("client-secret", repr(drive))
        self.assertNotIn("refresh-token", repr(drive))
        self.assertNotIn("app-token", repr(webdav))

    def test_stable_key_across_display_name_change(self) -> None:
        first = config_from_dict(self.base_data()).destinations[0]
        other = self.base_data()
        other["destinations"][0]["name"] = "renamed"
        second = config_from_dict(other).destinations[0]
        self.assertEqual(first.key, second.key)

    def test_duplicate_name_rejected(self) -> None:
        data = self.base_data()
        data["destinations"][1]["name"] = "OpenCloud"
        with self.assertRaises(ConfigError):
            config_from_dict(data)

    def test_duplicate_storage_target_rejected(self) -> None:
        data = self.base_data()
        data["destinations"].append(dict(data["destinations"][0], name="second"))
        with self.assertRaises(ConfigError):
            config_from_dict(data)

    def test_missing_google_credentials_rejected(self) -> None:
        data = self.base_data()
        del data["destinations"][1]["refresh_token"]
        with self.assertRaises(ConfigError):
            config_from_dict(data)

    def test_embedded_url_credentials_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            normalize_webdav_base_url("https://user:secret@cloud.example.com/")

    def test_folder_traversal_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            normalize_webdav_folder("backups/../other")
        with self.assertRaises(ConfigError):
            normalize_gdrive_folder("backups/other")

    def test_nested_webdav_folder(self) -> None:
        self.assertEqual(normalize_webdav_folder("/backups//home assistant/"), "backups/home assistant")

    def test_webdav_default_is_url_folder_google_default_is_backups(self) -> None:
        self.assertEqual(normalize_webdav_folder(None), "")
        self.assertEqual(normalize_webdav_folder(""), "")
        self.assertEqual(normalize_gdrive_folder(None), "backups")

    def test_sync_existing_and_log_level(self) -> None:
        data = self.base_data()
        data["sync_existing"] = True
        data["log_level"] = "debug"
        config = config_from_dict(data)
        self.assertTrue(config.sync_existing)
        self.assertEqual(config.log_level, "debug")
        data["log_level"] = "verbose"
        with self.assertRaises(ConfigError):
            config_from_dict(data)

    def test_load_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "options.json"
            path.write_text(json.dumps(self.base_data()), encoding="utf-8")
            config = load_config(path)
            self.assertEqual(len(config.destinations), 2)


class NamingTests(unittest.TestCase):
    def test_snapshot_stem(self) -> None:
        date = datetime(2026, 1, 31, 3, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            snapshot_stem(date, "Nachtbackup", "ab12cd34"),
            "20260131-030000_Nachtbackup_ab12cd34",
        )

    def test_unsafe_characters_are_replaced(self) -> None:
        result = clean_component('Nacht/Backup: äöü? "test"')
        self.assertNotIn("/", result)
        self.assertNotIn(":", result)
        self.assertNotIn('"', result)
        self.assertNotIn("?", result)
        self.assertIn("äöü", result)

    def test_empty_and_long_names(self) -> None:
        self.assertEqual(clean_component("  ...  "), "backup")
        self.assertEqual(clean_slug("../../etc/passwd"), "etc_passwd")
        long_name = "x" * 200
        self.assertLessEqual(len(clean_component(long_name, max_length=55)), 55)
        stem = snapshot_stem(datetime(2026, 1, 1, tzinfo=timezone.utc), long_name, "slug")
        self.assertLessEqual(len(stem), 15 + 1 + 55 + 1 + 80)


if __name__ == "__main__":
    unittest.main()
