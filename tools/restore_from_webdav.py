#!/usr/bin/env python3
"""List and restore Home Assistant backups mirrored by Backup Mirror to WebDAV.

Examples:
    python restore_from_webdav.py --url https://cloud.example/remote.php/dav/files/alice/ \
        --username alice --folder backups --list

    python restore_from_webdav.py --url https://cloud.example/remote.php/dav/files/alice/ \
        --username alice --folder backups --name 20260131-030000_Nachtbackup_abc123 \
        --output nachtbackup.tar

For snapshots stored in the "chunk folder" format (plain WebDAV servers), the
script downloads all chunks, verifies their SHA-256 values and joins them back
into one .tar file. Upload that file in Home Assistant under
Settings -> System -> Backups.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop>'
    b"<d:resourcetype/><d:getcontentlength/>"
    b"</d:prop></d:propfind>"
)
DAV_NS = {"d": "DAV:"}


def _normalise_url(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Ungültige WebDAV-URL.")
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    return f"{parts.scheme}://{parts.netloc}{path}"


def _quote_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in path.split("/") if part)


class WebDAV:
    def __init__(
        self,
        url: str,
        *,
        username: str,
        password: str,
        verify_tls: bool,
    ) -> None:
        self.raw_url = url
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.verify = verify_tls
        if username or password:
            self.session.auth = (username, password)
        self.session.headers.update({"User-Agent": "ha-backup-mirror-restore/0.1.0"})
        self.base_url: str | None = None
        self.folder = ""

    def close(self) -> None:
        self.session.close()

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", (15, 120))
        try:
            return self.session.request(method, url, **kwargs)
        except requests.RequestException as err:
            raise RuntimeError(f"Netzwerkfehler ({type(err).__name__}) bei {method}.") from err

    def _propfind(self, url: str, depth: str) -> requests.Response:
        return self._request(
            "PROPFIND",
            url,
            headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
            data=PROPFIND_BODY,
            allow_redirects=True,
        )

    def resolve_base(self) -> str:
        if self.base_url:
            return self.base_url
        raw = _normalise_url(self.raw_url)
        parts = urllib.parse.urlsplit(raw)
        origin = f"{parts.scheme}://{parts.netloc}"
        path = parts.path.rstrip("/")
        candidates: list[str] = []

        def add(value: str) -> None:
            value = value.rstrip("/") + "/"
            if value not in candidates:
                candidates.append(value)

        add(raw)
        user = urllib.parse.quote(self.username, safe="") if self.username else ""
        if not path:
            if user:
                add(f"{origin}/remote.php/dav/files/{user}/")
            add(f"{origin}/remote.php/webdav/")
            add(f"{origin}/webdav/")
            add(f"{origin}/dav/")
        elif path == "/remote.php/dav/files" and user:
            add(f"{origin}/remote.php/dav/files/{user}/")

        failures = []
        for candidate in candidates:
            response = self._propfind(candidate, "0")
            try:
                if response.status_code == 207:
                    self.base_url = candidate
                    return candidate
                if response.status_code in (401, 403):
                    raise RuntimeError(
                        f"Anmeldung fehlgeschlagen (HTTP {response.status_code}). "
                        "Bitte Benutzername und App-Passwort/Token prüfen."
                    )
                failures.append(f"{candidate} (HTTP {response.status_code})")
            finally:
                response.close()
        raise RuntimeError(
            "WebDAV-Basis-URL nicht gefunden. Bitte die vollständige WebDAV-URL angeben. "
            f"Versucht: {'; '.join(failures[:4])}"
        )

    def folder_url(self, folder: str) -> str:
        if not self.base_url:
            self.resolve_base()
        assert self.base_url is not None
        quoted = _quote_path(folder.strip("/"))
        return self.base_url + (quoted + "/" if quoted else "")

    def list_folder(self, folder: str) -> list[dict]:
        url = self.folder_url(folder)
        response = self._propfind(url, "1")
        try:
            if response.status_code in (401, 403):
                raise RuntimeError(f"Anmeldung fehlgeschlagen (HTTP {response.status_code}).")
            if response.status_code == 404:
                raise RuntimeError(f"Ordner '{folder}' existiert nicht auf dem Server.")
            if response.status_code != 207:
                raise RuntimeError(f"Auflistung fehlgeschlagen (HTTP {response.status_code}).")
            try:
                root = ET.fromstring(response.content)
            except ET.ParseError as err:
                raise RuntimeError("Der Server lieferte keine gültige WebDAV-Antwort.") from err
        finally:
            response.close()

        folder_path = urllib.parse.unquote(urllib.parse.urlsplit(url).path).rstrip("/") + "/"
        entries: list[dict] = []
        for node in root.findall("d:response", DAV_NS):
            href = node.findtext("d:href", default="", namespaces=DAV_NS)
            if not href:
                continue
            path = urllib.parse.unquote(urllib.parse.urlsplit(href).path)
            if not path.startswith(folder_path):
                continue
            relative = path[len(folder_path) :].strip("/")
            if not relative or "/" in relative:
                continue
            is_dir = node.find(".//d:resourcetype/d:collection", DAV_NS) is not None
            size_text = node.findtext(".//d:getcontentlength", default="", namespaces=DAV_NS)
            try:
                size = int(size_text) if size_text else None
            except ValueError:
                size = None
            entries.append({"name": relative, "is_dir": is_dir, "size": size})
        entries.sort(key=lambda item: item["name"])
        return entries

    def download(self, folder: str, name: str, output: Path) -> None:
        name = name.strip().strip("/")
        if not name or "/" in name or name in (".", ".."):
            raise RuntimeError("Ungültiger Snapshot-Name.")
        folder_url = self.folder_url(folder)

        if not name.endswith(".tar"):
            manifest_url = folder_url + urllib.parse.quote(name, safe="") + "/manifest.json"
            manifest_response = self._request("GET", manifest_url)
            try:
                if manifest_response.status_code == 200:
                    self._download_chunks(folder_url, name, manifest_response.content, output)
                    return
                if manifest_response.status_code in (401, 403):
                    raise RuntimeError(f"Anmeldung fehlgeschlagen (HTTP {manifest_response.status_code}).")
                if manifest_response.status_code not in (404, 410):
                    raise RuntimeError(
                        f"Manifest konnte nicht geladen werden (HTTP {manifest_response.status_code})."
                    )
            finally:
                manifest_response.close()

        file_name = name if name.endswith(".tar") else f"{name}.tar"
        file_url = folder_url + urllib.parse.quote(file_name, safe="")
        response = self._request("GET", file_url, stream=True)
        try:
            if response.status_code == 404:
                raise RuntimeError(
                    f"Weder Chunk-Ordner '{name}' noch Datei '{file_name}' gefunden. "
                    "Bitte zuerst mit --list die vorhandenen Namen anzeigen."
                )
            if response.status_code in (401, 403):
                raise RuntimeError(f"Anmeldung fehlgeschlagen (HTTP {response.status_code}).")
            if response.status_code != 200:
                raise RuntimeError(f"Download fehlgeschlagen (HTTP {response.status_code}).")
            self._stream_to_file(response, output, expected_size=None)
        finally:
            response.close()

    def _download_chunks(self, folder_url: str, name: str, manifest_bytes: bytes, output: Path) -> None:
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as err:
            raise RuntimeError("Manifest ist kein gültiges JSON.") from err
        if not isinstance(manifest, dict) or manifest.get("format") != "ha-backup-mirror-chunks-v1":
            raise RuntimeError("Unbekanntes Manifestformat.")
        chunks = manifest.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            raise RuntimeError("Manifest enthält keine Chunks.")
        expected_size = manifest.get("size")
        expected_sha = manifest.get("sha256")
        if not isinstance(expected_size, int) or not isinstance(expected_sha, str):
            raise RuntimeError("Manifest enthält keine gültige Größe/Prüfsumme.")

        base_url = folder_url + urllib.parse.quote(name, safe="") + "/"
        part_path = output.with_name(output.name + ".part")
        total_hash = hashlib.sha256()
        total_size = 0
        try:
            with part_path.open("wb") as handle:
                for index, chunk in enumerate(chunks, start=1):
                    if not isinstance(chunk, dict):
                        raise RuntimeError("Ungültiger Chunk-Eintrag im Manifest.")
                    chunk_name = chunk.get("name")
                    chunk_size = chunk.get("size")
                    chunk_sha = chunk.get("sha256")
                    if (
                        not isinstance(chunk_name, str)
                        or not chunk_name
                        or "/" in chunk_name
                        or "\\" in chunk_name
                        or chunk_name in (".", "..")
                        or not isinstance(chunk_size, int)
                        or not isinstance(chunk_sha, str)
                    ):
                        raise RuntimeError("Ungültiger Chunk-Eintrag im Manifest.")
                    print(f"Lade Chunk {index}/{len(chunks)}: {chunk_name} ...")
                    response = self._request(
                        "GET",
                        base_url + urllib.parse.quote(chunk_name, safe=""),
                        stream=True,
                    )
                    try:
                        if response.status_code != 200:
                            raise RuntimeError(
                                f"Chunk {chunk_name} konnte nicht geladen werden (HTTP {response.status_code})."
                            )
                        hasher = hashlib.sha256()
                        written = 0
                        for data in response.iter_content(chunk_size=1024 * 1024):
                            if not data:
                                continue
                            handle.write(data)
                            hasher.update(data)
                            total_hash.update(data)
                            written += len(data)
                            total_size += len(data)
                        if written != chunk_size:
                            raise RuntimeError(
                                f"Chunk {chunk_name} hat {written} statt {chunk_size} Bytes."
                            )
                        if hasher.hexdigest() != chunk_sha:
                            raise RuntimeError(f"Prüfsumme von Chunk {chunk_name} stimmt nicht.")
                    finally:
                        response.close()
            if total_size != expected_size:
                raise RuntimeError(f"Gesamtgröße stimmt nicht ({total_size} statt {expected_size} Bytes).")
            if total_hash.hexdigest() != expected_sha:
                raise RuntimeError("SHA-256 des zusammengesetzten Backups stimmt nicht.")
            part_path.replace(output)
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
        print(f"Backup wiederhergestellt: {output} ({total_size} Bytes, SHA-256 {expected_sha[:12]}…)")

    def _stream_to_file(self, response: requests.Response, output: Path, *, expected_size: int | None) -> None:
        part_path = output.with_name(output.name + ".part")
        total = 0
        try:
            with part_path.open("wb") as handle:
                for data in response.iter_content(chunk_size=1024 * 1024):
                    if data:
                        handle.write(data)
                        total += len(data)
            if expected_size is not None and total != expected_size:
                raise RuntimeError(f"Download unvollständig ({total} statt {expected_size} Bytes).")
            if total == 0:
                raise RuntimeError("Download lieferte eine leere Datei.")
            part_path.replace(output)
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
        print(f"Backup heruntergeladen: {output} ({total} Bytes)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--url", required=True, help="WebDAV-URL (am besten vollständig aus OpenCloud/Nextcloud kopieren)")
    parser.add_argument("--username", default="")
    parser.add_argument("--password", default=os.environ.get("WEBDAV_PASSWORD", ""))
    parser.add_argument("--folder", default="backups", help="Ordner auf dem WebDAV-Server (Standard: backups)")
    parser.add_argument("--list", action="store_true", help="vorhandene Snapshots auflisten")
    parser.add_argument("--name", help="Snapshot-Name bzw. .tar-Dateiname")
    parser.add_argument("--output", help="Zieldatei (.tar)")
    parser.add_argument("--insecure", action="store_true", help="TLS-Zertifikat nicht prüfen")
    args = parser.parse_args()

    if not args.list and not (args.name and args.output):
        parser.error("Bitte --list oder --name UND --output angeben.")
    password = args.password
    if args.username and not password:
        password = getpass.getpass(f"WebDAV-Passwort für {args.username}: ")

    client = WebDAV(
        args.url,
        username=args.username,
        password=password,
        verify_tls=not args.insecure,
    )
    try:
        client.resolve_base()
        if args.list:
            entries = client.list_folder(args.folder)
            if not entries:
                print(f"Keine Einträge in '{args.folder}' gefunden.")
            for entry in entries:
                if entry["is_dir"]:
                    print(f"{entry['name']}/")
                else:
                    size = f"  {entry['size']} Bytes" if entry["size"] is not None else ""
                    print(f"{entry['name']}{size}")
            if entries and not args.name:
                print("\nZum Wiederherstellen: --name <Name> --output <Zieldatei.tar>")
            return 0

        output = Path(args.output)
        if output.exists():
            print(f"Zieldatei existiert bereits: {output}", file=sys.stderr)
            return 2
        client.download(args.folder, args.name, output)
        print(
            "Datei in Home Assistant unter Einstellungen -> System -> Backups "
            "hochladen und wiederherstellen. Bei einem passwortgeschützten Backup "
            "wird das ursprüngliche Backup-Passwort benötigt."
        )
        return 0
    except (RuntimeError, OSError) as err:
        print(f"Fehler: {err}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
