"""Static checks for the Home Assistant add-on packaging files."""

from __future__ import annotations

import unittest

import yaml

from tests.support import ROOT

ADDON = ROOT / "backup_mirror"


class PackagingTests(unittest.TestCase):
    def test_repository_yaml(self) -> None:
        data = yaml.safe_load((ROOT / "repository.yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "Home Assistant Backup Mirror")

    def test_addon_config_options_match_schema(self) -> None:
        config = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["slug"], "backup_mirror")
        self.assertEqual(config["arch"], ["aarch64", "amd64"])
        self.assertTrue(config["hassio_api"])
        self.assertEqual(config["hassio_role"], "backup")
        self.assertIn("icon.png", {path.name for path in ADDON.iterdir()})
        self.assertIn("logo.png", {path.name for path in ADDON.iterdir()})
        self.assertEqual(set(config["options"]), set(config["schema"]))
        self.assertIsInstance(config["schema"]["destinations"], list)
        destination_schema = config["schema"]["destinations"][0]
        for field in ("name", "type", "url", "username", "password", "folder", "verify_tls"):
            self.assertIn(field, destination_schema)
        for field in ("client_id", "client_secret", "refresh_token"):
            self.assertIn(field, destination_schema)
        self.assertNotIn("parent_id", destination_schema)
        self.assertEqual(config["options"]["delay_minutes"], 20)
        self.assertEqual(config["options"]["chunk_size_mb"], 8)
        self.assertEqual(config["options"]["destinations"], [])

    def test_translations_cover_top_level_options(self) -> None:
        config = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        for language in ("de", "en"):
            translations = yaml.safe_load(
                (ADDON / "translations" / f"{language}.yaml").read_text(encoding="utf-8")
            )
            configuration = translations["configuration"]
            for key in config["schema"]:
                self.assertIn(key, configuration, f"{language}: missing translation for {key}")
            fields = configuration["destinations"]["fields"]
            for field in config["schema"]["destinations"][0]:
                self.assertIn(field, fields, f"{language}: missing destination translation for {field}")

    def test_dockerfile_has_required_labels_and_base(self) -> None:
        config = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        dockerfile = (ADDON / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn(f'io.hass.version="{config["version"]}"', dockerfile)
        self.assertIn('io.hass.type="app"', dockerfile)
        self.assertIn('io.hass.arch="aarch64|amd64"', dockerfile)
        self.assertIn("ghcr.io/home-assistant/base:3.23", dockerfile)

    def test_service_runscript_uses_unix_shebang(self) -> None:
        raw = (ADDON / "rootfs/etc/services.d/backup-mirror/run").read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertTrue(raw.startswith(b"#!/usr/bin/with-contenv bashio\n"))

    def test_versions_are_consistent(self) -> None:
        config = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        app_main = (ADDON / "app/main.py").read_text(encoding="utf-8")
        dockerfile = (ADDON / "Dockerfile").read_text(encoding="utf-8")
        version = config["version"]
        self.assertIn(f'VERSION = "{version}"', app_main)
        self.assertIn(f'io.hass.version="{version}"', dockerfile)
        changelog = (ADDON / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## {version}", changelog)


if __name__ == "__main__":
    unittest.main()
