#!/usr/bin/env python3
"""Create a Google Drive refresh token for the Backup Mirror add-on.

This helper runs on your PC, not inside Home Assistant. It uses the OAuth 2.0
"Desktop app" flow with PKCE and a loopback redirect. Requirements:

1. Enable the Google Drive API in a Google Cloud project.
2. Configure an OAuth consent screen.
3. Create an OAuth client ID of type "Desktop app".
4. Run:
   python google_oauth.py --client-id YOUR_ID --client-secret YOUR_SECRET

The script never stores the token itself. Copy the printed values into the
add-on configuration. The scope is ``drive.file``: the add-on can only see
files and folders it creates itself.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.file"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(os.urandom(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def build_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


class _CallbackHandler(BaseHTTPRequestHandler):
    server_version = "BackupMirrorOAuth/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/":
            self._html(404, "Nicht gefunden.")
            return
        query = urllib.parse.parse_qs(parsed.query)
        result = {
            "state": (query.get("state") or [""])[0],
            "code": (query.get("code") or [""])[0],
            "error": (query.get("error") or [""])[0],
            "error_description": (query.get("error_description") or [""])[0],
        }
        self.server.result = result  # type: ignore[attr-defined]
        self.server.event.set()  # type: ignore[attr-defined]
        if result["error"]:
            self._html(400, f"Google hat die Anmeldung abgelehnt: {result['error']}")
        else:
            self._html(
                200,
                "Anmeldung erfolgreich. Du kannst dieses Browserfenster schließen "
                "und zur Kommandozeile zurückkehren.",
            )

    def _html(self, status: int, message: str) -> None:
        body = (
            "<!doctype html><html lang='de'><meta charset='utf-8'>"
            "<title>Backup Mirror – Google Drive</title>"
            "<body style='font-family:sans-serif;max-width:40rem;margin:3rem auto'>"
            f"<h1>Backup Mirror</h1><p>{message}</p></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _CallbackServer(HTTPServer):
    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _CallbackHandler)
        self.event = threading.Event()
        self.result: dict[str, str] | None = None


def _exchange_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict:
    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Token-Austausch fehlgeschlagen (HTTP {err.code}): {detail}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(f"Google ist nicht erreichbar: {err.reason}") from err
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--client-id", default=os.environ.get("GOOGLE_CLIENT_ID", ""))
    parser.add_argument("--client-secret", default=os.environ.get("GOOGLE_CLIENT_SECRET", ""))
    parser.add_argument("--port", type=int, default=8765, help="loopback callback port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="nur die URL ausgeben")
    parser.add_argument("--timeout", type=int, default=300, help="Wartezeit auf den Browser in Sekunden")
    args = parser.parse_args()

    client_id = args.client_id or input("Google OAuth Client-ID: ").strip()
    client_secret = args.client_secret or getpass.getpass("Google OAuth Client-Secret: ").strip()
    if not client_id or not client_secret:
        print("Client-ID und Client-Secret werden benötigt.", file=sys.stderr)
        return 2
    if not 1 <= args.port <= 65535:
        print("Ungültiger Port.", file=sys.stderr)
        return 2

    redirect_uri = f"http://127.0.0.1:{args.port}/"
    state = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()
    auth_url = build_auth_url(
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
    )

    print("Öffne die folgende URL im Browser (Google-Konto mit dem Backup-Ziel):")
    print(auth_url)
    if not args.no_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:  # noqa: BLE001 - the printed URL is the fallback
            pass
    print(f"\nWarte auf die Freigabe über {redirect_uri} ...")

    server = _CallbackServer(("127.0.0.1", args.port))
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        if not server.event.wait(args.timeout):
            print("Zeitlimit erreicht. Bitte erneut starten.", file=sys.stderr)
            return 1
    finally:
        server.server_close()

    result = server.result or {}
    if result.get("error"):
        print(
            f"Google hat die Anmeldung abgelehnt: {result.get('error')} "
            f"{result.get('error_description', '')}",
            file=sys.stderr,
        )
        return 1
    if result.get("state") != state:
        print("OAuth-State stimmt nicht. Vorgang abgebrochen.", file=sys.stderr)
        return 1
    code = result.get("code")
    if not code:
        print("Kein Autorisierungscode erhalten.", file=sys.stderr)
        return 1

    try:
        payload = _exchange_code(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=verifier,
        )
    except RuntimeError as err:
        print(err, file=sys.stderr)
        return 1

    refresh_token = payload.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        print(
            "Google hat keinen Refresh-Token geliefert. Bitte den Zugriff in den "
            "Google-Kontoeinstellungen entfernen ('Drittanbieter-Apps mit "
            "Kontozugriff') und das Skript erneut ausführen.",
            file=sys.stderr,
        )
        return 1

    print("\nFertig. Diese Werte in die Add-on-Konfiguration eintragen:\n")
    print("destinations:")
    print("  - name: google-drive")
    print("    type: gdrive")
    print("    folder: backups")
    print(f"    client_id: {json.dumps(client_id)}")
    print(f"    client_secret: {json.dumps(client_secret)}")
    print(f"    refresh_token: {json.dumps(refresh_token)}")
    print(
        "\nWichtig: Bei OAuth-Apps im Status 'Testing' verfallen Refresh-Tokens nach 7 Tagen. "
        "Für unbeaufsichtigte Backups die App im Google-Cloud-Konsolen-OAuth-Zustimmungsbildschirm "
        "auf 'In Produktion' stellen (für private Nutzung kann sie unverifiziert bleiben) "
        "oder den Token bei Bedarf neu erzeugen."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
