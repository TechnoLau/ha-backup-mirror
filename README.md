# Backup Mirror

Spiegelt fertige Home-Assistant-Backups automatisch auf einen oder mehrere
externe Speicherorte:

- **WebDAV / OpenCloud / Nextcloud** – schreibt standardmäßig direkt in den
  Ordner der WebDAV-URL; ein optionaler Unterordner kann über `folder` gesetzt
  werden. Typische WebDAV-Pfade werden automatisch erkannt.
- **Google Drive** – legt automatisch den Ordner `backups` an und nutzt die
  Drive-API mit wiederaufnehmbaren Uploads.

Die Übertragung erfolgt in kleinen Paketen (Standard: 8 MiB), damit
Cloudflare- oder Reverse-Proxy-Limits für große Requests nicht greifen. Alte
externe Kopien können nach einer konfigurierbaren Anzahl automatisch entfernt
werden. Die automatische Aufräumung löscht nur externe Kopien; lokale Backups
werden nur gelöscht, wenn du sie in der Weboberfläche ausdrücklich löschst.

Die Weboberfläche (Ingress-Panel) erlaubt manuelles Spiegeln, Einstellen der
Aufbewahrung und gezieltes Löschen von Zielkopien oder HA-Backups.

Die ausführliche Anleitung steht in [DOCS.md](backup_mirror/DOCS.md).

## Schnellstart

1. Das Verzeichnis `ha-backup-mirror` als Repository in Home Assistant
   hinzufügen (oder den Inhalt von `backup_mirror/` lokal unter
   `/local_apps/backup_mirror/` ablegen).
2. Add-on **Backup Mirror** installieren und starten.
3. In der Add-on-Konfiguration mindestens ein Ziel eintragen.
4. Optional `sync_existing: true` setzen, um bereits vorhandene Backups
   nachträglich zu spiegeln.

## Projektstruktur

```text
ha-backup-mirror/
├── repository.yaml              # Add-on-Repository für Home Assistant
├── backup_mirror/               # Das eigentliche Add-on
│   ├── config.yaml              # Add-on-Metadaten, Optionen und Schema
│   ├── Dockerfile
│   ├── DOCS.md
│   ├── rootfs/                  # s6-Startskript
│   └── app/                     # Python-Anwendung
├── tools/
│   ├── google_oauth.py          # erzeugt einen Google-Drive-Refresh-Token
│   └── restore_from_webdav.py   # stellt Chunk-Backups wieder her
└── tests/                       # unittest-Suite mit lokalen Mock-Servern
```

## Tests

Voraussetzung: Python 3.10 oder neuer sowie `requests` und `PyYAML` (nur für
die Tests; das Add-on selbst braucht nur `requests`).

```bash
cd ha-backup-mirror
python -m unittest discover -s tests -t . -v
```

Die Tests starten lokale Mock-Server für Supervisor, WebDAV/TUS und Google
Drive und prüfen unter anderem:

- 20-Minuten-Wartezeit und Erstinstallation
- mehrere Ziele mit unabhängigen Wiederholungen
- Chunk-Upload, TUS-Upload, Wiederaufnahme nach Fehlern
- Retention (nur externe Kopien)
- manuelles Spiegeln, Aufbewahrung und Löschen in der Weboberfläche
- Wiederherstellung von Chunk-Backups

## Lizenz

MIT – siehe [LICENSE](LICENSE).
