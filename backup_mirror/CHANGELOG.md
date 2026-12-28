# Changelog

## 0.1.0

- Erste Version
- Erkennt neue Backups über die Supervisor-Backup-API
- Spiegelt nach einer Wartezeit (Standard 20 Minuten) auf WebDAV/OpenCloud und
  Google Drive
- Chunk-Uploads mit Standardgröße 8 MiB
- TUS-Unterstützung für OpenCloud (eine einzelne `.tar`-Datei)
- Chunk-Ordner-Fallback für andere WebDAV-Server
- Automatische Erkennung typischer WebDAV-Pfade und automatisches Anlegen des
  Zielordners
- Optionale Aufbewahrung der letzten N externen Kopien pro Ziel
- Wiederholung fehlgeschlagener Uploads mit Backoff
- OAuth-Helfer für Google Drive und Wiederherstellungs-Tool für Chunk-Backups
