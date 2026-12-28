"""Small web UI with manual mirror, retention and delete actions via HA ingress."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .errors import SupervisorError

_LOGGER = logging.getLogger(__name__)

MAX_ITEMS = 200

PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backup Mirror</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; background: #f5f7fb; color: #1c2434; }
  main { max-width: 980px; margin: 0 auto; padding: 20px; }
  h1 { font-size: 1.4rem; margin: 8px 0 4px; }
  h2 { font-size: 1rem; margin: 0 0 10px; }
  .sub { color: #5b6b82; font-size: .9rem; margin-bottom: 12px; }
  .card { background: #fff; border-radius: 12px; padding: 16px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }
  button { border: 0; border-radius: 8px; padding: 10px 16px; font-size: .95rem; cursor: pointer; background: #1f6feb; color: #fff; }
  button.secondary { background: #e7edf7; color: #1c2434; }
  button.danger { background: #b42318; color: #fff; }
  button.small { padding: 5px 9px; font-size: .78rem; }
  button:disabled { opacity: .5; cursor: default; }
  table { width: 100%; border-collapse: collapse; font-size: .88rem; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid #eef1f6; vertical-align: top; }
  th { color: #5b6b82; font-weight: 600; }
  .ok { color: #1a7f37; } .pending { color: #9a6700; } .err { color: #b42318; } .muted { color: #5b6b82; }
  .msg { margin: 0 0 12px; font-size: .88rem; color: #1f6feb; min-height: 1.2em; }
  .hint { font-size: .82rem; color: #5b6b82; margin-top: 10px; }
  .path { font-size: .78rem; color: #5b6b82; word-break: break-all; margin-top: 2px; }
  .copy { margin-bottom: 8px; }
  .actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .badge { display: inline-block; margin-top: 4px; padding: 1px 6px; border-radius: 4px; background: #fff3cd; color: #7a5600; font-size: .75rem; }
  code { background: #eef1f6; padding: 1px 5px; border-radius: 4px; }
  input[type=number] { width: 100px; padding: 8px; border: 1px solid #cfd8e3; border-radius: 8px; font-size: .95rem; margin-right: 8px; }
</style>
</head>
<body>
<main>
  <h1>Backup Mirror</h1>
  <div class="sub" id="status">Lade Status ...</div>
  <div class="msg" id="msg"></div>

  <div class="card">
    <h2>Manueller Test</h2>
    <button id="newest">Neuestes Backup jetzt spiegeln</button>
    <div class="hint">Umgeht die Wartezeit (Standard 20 Minuten) und spiegelt sofort auf alle Ziele – zum Testen.</div>
  </div>

  <div class="card">
    <h2>Aufbewahrung</h2>
    <label for="keepLast">Backups pro Ziel behalten:</label>
    <input id="keepLast" type="number" min="0" max="1000" step="1">
    <button onclick="saveKeepLast()">Speichern</button>
    <div class="hint">0 = alle behalten. Gilt für jedes Ziel. Ältere, vom Add-on gespiegelte Kopien werden auf den Zielen gelöscht. Home-Assistant-Backups werden dadurch nicht gelöscht.</div>
  </div>

  <div class="card">
    <table>
      <thead><tr><th>Backup</th><th>Datum</th><th>Größe</th><th>Status</th><th>Aktionen</th></tr></thead>
      <tbody id="rows"><tr><td colspan="5">Lade ...</td></tr></tbody>
    </table>
  </div>
  <div class="hint">Status wird alle 4 Sekunden aktualisiert. „HA-Backup löschen“ entfernt das Backup aus Home Assistant; Zielkopien bleiben bestehen und können einzeln gelöscht werden.</div>
</main>
<script>
const fmt = (iso) => { if (!iso) return '–'; const d = new Date(iso); return d.toLocaleString('de-DE'); };
const escapeHtml = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function showMessage(text) { document.getElementById('msg').textContent = text || ''; }
async function postJson(path, payload) {
  const res = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  let data = {};
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}
async function mirror(slug, button) {
  if (button) button.disabled = true;
  try {
    const data = await postJson('api/mirror', { slug: slug || null });
    showMessage('Spiegelung gestartet: ' + (data.name || data.slug || 'neuestes Backup'));
    setTimeout(refresh, 600);
  } catch (e) { showMessage('Fehler: ' + e.message); }
  finally { if (button) button.disabled = false; }
}
async function deleteRemote(slug, key, destName, button) {
  if (!confirm('Zielkopie von Backup ' + slug + ' auf ' + destName + ' wirklich löschen?')) return;
  if (button) button.disabled = true;
  try {
    await postJson('api/delete-remote', { slug: slug, destination_key: key });
    showMessage('Löschanfrage für Zielkopie gesendet.');
    setTimeout(refresh, 600);
  } catch (e) { showMessage('Fehler: ' + e.message); }
  finally { if (button) button.disabled = false; }
}
async function deleteSource(slug, name, button) {
  if (!confirm('Backup „' + name + '“ wirklich aus Home Assistant löschen? Das kann nicht rückgängig gemacht werden. Zielkopien bleiben bestehen.')) return;
  if (button) button.disabled = true;
  try {
    await postJson('api/delete-source', { slug: slug });
    showMessage('Löschanfrage für Home-Assistant-Backup gesendet.');
    setTimeout(refresh, 600);
  } catch (e) { showMessage('Fehler: ' + e.message); }
  finally { if (button) button.disabled = false; }
}
async function saveKeepLast() {
  const input = document.getElementById('keepLast');
  const value = Number(input.value);
  if (!Number.isInteger(value) || value < 0 || value > 1000) {
    showMessage('Bitte eine ganze Zahl zwischen 0 und 1000 eingeben.');
    return;
  }
  try {
    const data = await postJson('api/settings', { keep_last: value });
    showMessage('Aufbewahrung gespeichert: ' + data.keep_last + ' Kopien pro Ziel.');
    input.blur();
    refresh();
  } catch (e) { showMessage('Fehler: ' + e.message); }
}
function statusCell(item) {
  if (!item.deliveries.length) {
    return item.eligible ? '<span class="pending">eingeplant ' + (item.due_at ? fmt(item.due_at) : '') + '</span>' : '<span class="muted">nicht für Spiegelung vorgemerkt</span>';
  }
  return item.deliveries.map(d => {
    let label; let cls;
    if (d.pruned_at) { label = 'Zielkopie gelöscht ' + fmt(d.pruned_at); cls = 'muted'; }
    else if (d.status === 'success') { label = 'gespiegelt ' + (d.uploaded_at ? fmt(d.uploaded_at) : ''); cls = 'ok'; }
    else if (d.status === 'pending') { label = 'ausstehend' + (d.error ? ' (' + d.error + ')' : ''); cls = 'pending'; }
    else { label = d.status; cls = 'err'; }
    let html = '<div class="copy"><div><span class="' + cls + '">' + escapeHtml(d.destination) + ': ' + escapeHtml(label) + '</span>';
    if (!d.pruned_at && d.status === 'success') {
      html += ' <button class="small secondary" data-action="delete-remote" data-slug="' + escapeHtml(item.slug) + '" data-key="' + escapeHtml(d.key) + '" data-dest="' + escapeHtml(d.destination) + '">Ziel löschen</button>';
    }
    html += '</div>';
    if (d.remote_path) html += '<div class="path">' + escapeHtml(d.remote_path) + '</div>';
    html += '</div>';
    return html;
  }).join('');
}
async function refresh() {
  try {
    const res = await fetch('api/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const s = await res.json();
    document.getElementById('status').textContent = (s.error ? 'Fehler: ' + s.error + ' · ' : '') + s.destinations.length + ' Ziel(e): ' + s.destinations.map(d => d.name).join(', ') + (s.destinations.length ? '' : ' (noch keines konfiguriert)');
    const input = document.getElementById('keepLast');
    if (document.activeElement !== input) input.value = s.keep_last;
    const rows = document.getElementById('rows');
    if (!s.backups.length) { rows.innerHTML = '<tr><td colspan="5">Keine Backups gefunden</td></tr>'; return; }
    rows.innerHTML = s.backups.map(item => {
      const sourceGone = item.source_missing;
      const actions = sourceGone ? '' :
        '<div class="actions">' +
        '<button class="secondary" data-action="mirror" data-slug="' + escapeHtml(item.slug) + '">Jetzt spiegeln</button>' +
        '<button class="danger" data-action="delete-source" data-slug="' + escapeHtml(item.slug) + '" data-name="' + escapeHtml(item.name) + '">HA-Backup löschen</button>' +
        '</div>';
      return '<tr>' +
        '<td><strong>' + escapeHtml(item.name) + '</strong><br><code>' + escapeHtml(item.slug) + '</code>' + (sourceGone ? '<br><span class="badge">nur Zielkopie</span>' : '') + '</td>' +
        '<td>' + escapeHtml(fmt(item.date)) + '</td>' +
        '<td>' + (item.size_mb != null ? escapeHtml(String(item.size_mb)) + ' MB' : '–') + '</td>' +
        '<td>' + statusCell(item) + '</td>' +
        '<td>' + actions + '</td>' +
        '</tr>';
    }).join('');
  } catch (e) {
    document.getElementById('status').textContent = 'Status konnte nicht geladen werden: ' + e.message;
  }
}
document.getElementById('rows').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const action = button.dataset.action;
  const slug = button.dataset.slug;
  if (action === 'mirror') mirror(slug, button);
  else if (action === 'delete-remote') deleteRemote(slug, button.dataset.key, button.dataset.dest, button);
  else if (action === 'delete-source') deleteSource(slug, button.dataset.name, button);
});
document.getElementById('newest').addEventListener('click', (event) => mirror(null, event.currentTarget));
setInterval(refresh, 4000);
refresh();
</script>
</body>
</html>
"""


def _remote_path(remote_ref_text: str | None) -> str | None:
    if not remote_ref_text:
        return None
    try:
        remote_ref = json.loads(remote_ref_text)
    except ValueError:
        return None
    if not isinstance(remote_ref, dict):
        return None
    value = remote_ref.get("path") or remote_ref.get("name")
    return str(value) if value else None


def _delivery_state(delivery: Any, destination_names: dict[str, str]) -> dict[str, Any]:
    return {
        "key": delivery["destination_key"],
        "destination": destination_names.get(
            delivery["destination_key"], delivery["destination_name"]
        ),
        "status": delivery["status"],
        "error": delivery["last_error"],
        "uploaded_at": delivery["uploaded_at"],
        "pruned_at": delivery["pruned_at"],
        "attempts": delivery["attempts"],
        "remote_path": _remote_path(delivery["remote_ref"]),
    }


def build_state(service: Any) -> dict[str, Any]:
    """Collect the UI state from the Supervisor and the local database."""

    try:
        backups = service.source.list_backups()
        error = None
    except Exception as err:  # noqa: BLE001 - shown in the UI
        backups = []
        error = str(err)

    source_slugs = {info.slug for info in backups}
    items: dict[str, dict[str, Any]] = {}
    destination_names = {dest.key: dest.name for dest in service.destinations.values()}
    configured_keys = set(destination_names)

    def configured_deliveries(slug: str) -> list[Any]:
        return [
            delivery
            for delivery in service.state.deliveries_for_slug(slug)
            if delivery["destination_key"] in configured_keys
        ]

    for info in backups:
        row = service.state.get_backup(info.slug)
        deliveries = configured_deliveries(info.slug) if row is not None else []
        items[info.slug] = {
            "slug": info.slug,
            "name": info.name,
            "date": info.date_iso,
            "type": info.type,
            "size_mb": info.size_mb,
            "eligible": bool(row["eligible"]) if row is not None else False,
            "due_at": row["due_at"] if row is not None else None,
            "source_missing": False,
            "deliveries": [_delivery_state(d, destination_names) for d in deliveries],
        }

    # Keep remote copies that no longer have a local Home Assistant backup
    # visible, so they can still be deleted manually.
    for row in service.state.list_backups():
        slug = row["slug"]
        if slug in source_slugs:
            continue
        deliveries = configured_deliveries(slug)
        if not any(
            d["status"] == "success" and not d["pruned_at"] for d in deliveries
        ):
            continue
        items[slug] = {
            "slug": slug,
            "name": row["name"],
            "date": row["backup_date"],
            "type": row["backup_type"],
            "size_mb": row["size_mb"],
            "eligible": False,
            "due_at": None,
            "source_missing": True,
            "deliveries": [_delivery_state(d, destination_names) for d in deliveries],
        }

    ordered = sorted(items.values(), key=lambda item: item["date"], reverse=True)
    return {
        "now": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "error": error,
        "keep_last": service.keep_last,
        "destinations": [
            {"key": dest.key, "name": dest.name} for dest in service.destinations.values()
        ],
        "backups": ordered[:MAX_ITEMS],
        "queue": service.commands.qsize() if service.commands is not None else 0,
    }


class _Handler(BaseHTTPRequestHandler):
    server_version = "BackupMirrorUI/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    @property
    def service(self) -> Any:
        return self.server.service  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _read_json(self) -> tuple[bool, dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 65536:
            self._json(400, {"error": "Ungültige Anfragegröße"})
            return False, {}
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "Ungültiges JSON"})
            return False, {}
        if not isinstance(payload, dict):
            self._json(400, {"error": "Ungültiges JSON"})
            return False, {}
        return True, payload

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(200, build_state(self.service))
            return
        if path == "/healthz":
            self._send(200, b"ok", "text/plain; charset=utf-8")
            return
        self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        handlers = {
            "/api/mirror": self._post_mirror,
            "/api/delete-remote": self._post_delete_remote,
            "/api/delete-source": self._post_delete_source,
            "/api/settings": self._post_settings,
        }
        handler = handlers.get(path)
        if handler is None:
            self._json(404, {"error": "Not found"})
            return
        ok, payload = self._read_json()
        if ok:
            handler(payload)

    def _post_mirror(self, payload: dict[str, Any]) -> None:
        slug = payload.get("slug")
        if slug is not None and (not isinstance(slug, str) or not slug.strip()):
            self._json(400, {"error": "Ungültige Backup-ID"})
            return
        service = self.service
        if not service.destinations:
            self._json(
                409,
                {"error": "Keine Ziele konfiguriert. Bitte zuerst unter Konfiguration ein Ziel eintragen."},
            )
            return
        name = None
        try:
            backups = service.source.list_backups()
            if slug:
                match = next((b for b in backups if b.slug == slug), None)
                if match is None:
                    self._json(404, {"error": "Backup existiert nicht (mehr)"})
                    return
                name = match.name
            elif backups:
                name = max(backups, key=lambda item: item.date).name
            else:
                self._json(409, {"error": "Es gibt keine Backups zum Spiegeln"})
                return
        except Exception as err:  # noqa: BLE001 - shown in the UI
            self._json(502, {"error": str(err)})
            return
        service.enqueue_manual(slug or None)
        _LOGGER.info("Manueller Spiegel-Button geklickt: %s", name or slug)
        self._json(202, {"queued": True, "slug": slug, "name": name})

    def _post_delete_remote(self, payload: dict[str, Any]) -> None:
        slug = payload.get("slug")
        destination_key = payload.get("destination_key")
        if not isinstance(slug, str) or not slug or not isinstance(destination_key, str) or not destination_key:
            self._json(400, {"error": "Ungültige Anfrage"})
            return
        service = self.service
        delivery = service.state.get_delivery(slug, destination_key)
        if delivery is None or delivery["status"] != "success" or delivery["pruned_at"]:
            self._json(409, {"error": "Keine löschbare Zielkopie gefunden"})
            return
        service.enqueue_delete_remote(slug, destination_key)
        _LOGGER.info("Manuelles Löschen einer Zielkopie angefordert: %s / %s", slug, destination_key)
        self._json(202, {"queued": True})

    def _post_delete_source(self, payload: dict[str, Any]) -> None:
        slug = payload.get("slug")
        if not isinstance(slug, str) or not slug:
            self._json(400, {"error": "Ungültige Backup-ID"})
            return
        service = self.service
        try:
            backups = service.source.list_backups()
        except Exception as err:  # noqa: BLE001 - shown in the UI
            self._json(502, {"error": str(err)})
            return
        if not any(info.slug == slug for info in backups):
            self._json(404, {"error": "Backup existiert nicht (mehr)"})
            return
        service.enqueue_delete_source(slug)
        _LOGGER.info("Manuelles Löschen eines HA-Backups angefordert: %s", slug)
        self._json(202, {"queued": True})

    def _post_settings(self, payload: dict[str, Any]) -> None:
        value = payload.get("keep_last")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 1000:
            self._json(400, {"error": "keep_last muss eine ganze Zahl zwischen 0 und 1000 sein"})
            return
        try:
            self.service.set_keep_last(value)
        except SupervisorError as err:
            self._json(502, {"error": str(err)})
            return
        except Exception as err:  # noqa: BLE001 - shown in the UI
            self._json(502, {"error": str(err)})
            return
        self._json(200, {"keep_last": value})


class ControlServer:
    """Run the UI HTTP server in a background thread."""

    def __init__(self, service: Any, *, host: str = "0.0.0.0", port: int = 8099) -> None:
        self.httpd = ThreadingHTTPServer((host, port), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.service = service  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="backup-mirror-ui")

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    def start(self) -> None:
        self._thread.start()
        _LOGGER.info("Manuelle Spiegelung und Verwaltung aktiv (Port %s).", self.port)

    def close(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
