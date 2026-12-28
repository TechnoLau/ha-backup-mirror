"""Small web UI with a manual mirror button, reachable through HA ingress."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

MAX_ITEMS = 30

PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backup Mirror</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; background: #f5f7fb; color: #1c2434; }
  main { max-width: 900px; margin: 0 auto; padding: 20px; }
  h1 { font-size: 1.4rem; margin: 8px 0 4px; }
  .sub { color: #5b6b82; font-size: .9rem; margin-bottom: 16px; }
  .card { background: #fff; border-radius: 12px; padding: 16px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }
  button { border: 0; border-radius: 8px; padding: 10px 16px; font-size: .95rem; cursor: pointer; background: #1f6feb; color: #fff; }
  button.secondary { background: #e7edf7; color: #1c2434; }
  button:disabled { opacity: .5; cursor: default; }
  table { width: 100%; border-collapse: collapse; font-size: .88rem; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid #eef1f6; vertical-align: top; }
  th { color: #5b6b82; font-weight: 600; }
  .ok { color: #1a7f37; } .pending { color: #9a6700; } .err { color: #b42318; }
  .msg { margin-top: 10px; font-size: .88rem; color: #5b6b82; }
  .hint { font-size: .82rem; color: #5b6b82; margin-top: 12px; }
  code { background: #eef1f6; padding: 1px 5px; border-radius: 4px; }
</style>
</head>
<body>
<main>
  <h1>Backup Mirror</h1>
  <div class="sub" id="status">Lade Status ...</div>
  <div class="card">
    <button id="newest" onclick="mirror(null)">Neuestes Backup jetzt spiegeln</button>
    <div class="hint">Umgeht die Wartezeit (Standard 20 Minuten) und spiegelt sofort auf alle Ziele – zum Testen.</div>
    <div class="msg" id="msg"></div>
  </div>
  <div class="card">
    <table>
      <thead><tr><th>Backup</th><th>Datum</th><th>Größe</th><th>Status</th><th></th></tr></thead>
      <tbody id="rows"><tr><td colspan="5">Lade ...</td></tr></tbody>
    </table>
  </div>
  <div class="hint">Status wird alle 4 Sekunden aktualisiert.</div>
</main>
<script>
const fmt = (iso) => { if (!iso) return '–'; const d = new Date(iso); return d.toLocaleString('de-DE'); };
async function mirror(slug) {
  const btn = slug ? document.querySelector(`button[data-slug="${CSS.escape(slug)}"]`) : document.getElementById('newest');
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('api/mirror', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug: slug || null }) });
    const data = await res.json();
    document.getElementById('msg').textContent = data.queued ? 'Spiegelung gestartet: ' + (data.name || data.slug || 'neuestes Backup') : ('Fehler: ' + (data.error || res.status));
    if (data.queued) setTimeout(refresh, 500);
  } catch (e) {
    document.getElementById('msg').textContent = 'Fehler: ' + e;
  } finally { if (btn) btn.disabled = false; }
}
function statusCell(item) {
  if (!item.deliveries.length) {
    return item.eligible ? '<span class="pending">eingeplant ' + (item.due_at ? fmt(item.due_at) : '') + '</span>' : '<span class="pending">nicht für Spiegelung vorgemerkt</span>';
  }
  return item.deliveries.map(d => {
    const label = d.status === 'success' ? 'gespiegelt ' + (d.uploaded_at ? fmt(d.uploaded_at) : '') : (d.status === 'pending' ? 'ausstehend' + (d.error ? ' (' + d.error + ')' : '') : d.status);
    const cls = d.status === 'success' ? 'ok' : (d.status === 'pending' ? 'pending' : 'err');
    return '<div><span class="' + cls + '">' + escapeHtml(d.destination) + ': ' + escapeHtml(label) + '</span></div>';
  }).join('');
}
function escapeHtml(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function refresh() {
  try {
    const res = await fetch('api/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const s = await res.json();
    document.getElementById('status').textContent = (s.error ? 'Fehler: ' + s.error + ' · ' : '') + s.destinations.length + ' Ziel(e): ' + s.destinations.map(d => d.name).join(', ') + (s.destinations.length ? '' : ' (noch keines konfiguriert)');
    const rows = document.getElementById('rows');
    if (!s.backups.length) { rows.innerHTML = '<tr><td colspan="5">Keine Backups gefunden</td></tr>'; return; }
    rows.innerHTML = s.backups.map(item => '<tr>' +
      '<td><strong>' + escapeHtml(item.name) + '</strong><br><code>' + escapeHtml(item.slug) + '</code></td>' +
      '<td>' + escapeHtml(fmt(item.date)) + '</td>' +
      '<td>' + (item.size_mb != null ? escapeHtml(String(item.size_mb)) + ' MB' : '–') + '</td>' +
      '<td>' + statusCell(item) + '</td>' +
      '<td><button class="secondary" data-slug="' + escapeHtml(item.slug) + '" onclick="mirror(this.dataset.slug)">Jetzt spiegeln</button></td>' +
      '</tr>').join('');
  } catch (e) {
    document.getElementById('status').textContent = 'Status konnte nicht geladen werden: ' + e;
  }
}
setInterval(refresh, 4000);
refresh();
</script>
</body>
</html>
"""


def build_state(service: Any) -> dict[str, Any]:
    """Collect the UI state from the Supervisor and the local database."""

    try:
        backups = service.source.list_backups()
        error = None
    except Exception as err:  # noqa: BLE001 - shown in the UI
        backups = []
        error = str(err)

    items: list[dict[str, Any]] = []
    for info in sorted(backups, key=lambda item: item.date, reverse=True)[:MAX_ITEMS]:
        row = service.state.get_backup(info.slug)
        deliveries = service.state.deliveries_for_slug(info.slug) if row is not None else []
        items.append(
            {
                "slug": info.slug,
                "name": info.name,
                "date": info.date_iso,
                "type": info.type,
                "size_mb": info.size_mb,
                "eligible": bool(row["eligible"]) if row is not None else False,
                "due_at": row["due_at"] if row is not None else None,
                "deliveries": [
                    {
                        "destination": d["destination_name"],
                        "status": d["status"],
                        "error": d["last_error"],
                        "uploaded_at": d["uploaded_at"],
                        "attempts": d["attempts"],
                    }
                    for d in deliveries
                ],
            }
        )

    return {
        "now": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "error": error,
        "destinations": [{"name": dest.name} for dest in service.destinations.values()],
        "backups": items,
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
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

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
        if path != "/api/mirror":
            self._json(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 65536:
            self._json(400, {"error": "Ungültige Anfragegröße"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "Ungültiges JSON"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "Ungültiges JSON"})
            return
        slug = payload.get("slug")
        if slug is not None and (not isinstance(slug, str) or not slug.strip()):
            self._json(400, {"error": "Ungültige Backup-ID"})
            return
        service = self.service
        if not service.destinations:
            self._json(409, {"error": "Keine Ziele konfiguriert. Bitte zuerst unter Konfiguration ein Ziel eintragen."})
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
        _LOGGER.info("Manueller Spiegel-Button aktiv (Port %s).", self.port)

    def close(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
