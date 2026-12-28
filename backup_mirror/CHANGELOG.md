# Changelog

## 0.4.0

- Eigene Aufbewahrungsanzahl (`keep_last`) entfernt
- Löschungen werden aus Home Assistant gespiegelt: Wird ein Backup in Home
  Assistant gelöscht, entfernt das Add-on nach kurzer Bestätigung die
  zugehörigen Zielkopien
- Der HA-Backup-Löschen-Button wurde entfernt; in der Weboberfläche können
  weiterhin einzelne Zielkopien gelöscht werden
- Integration in Home Assistant erkennt weiterhin alle Backups und zeigt sie
  in der Weboberfläche an

## 0.3.2

- Weboberfläche listet bis zu 200 Backups, damit auch ältere Backups direkt
  gelöscht werden können

## 0.3.1

- Aufbewahrung aus der Weboberfläche wird in der Add-on-Datenbank gespeichert
  und bleibt über Neustarts erhalten
- Weboberfläche blendet Kopien von nicht mehr konfigurierten Zielen aus
- Feinschliff der Lösch- und Aufbewahrungs-Ansicht

## 0.3.0

- WebDAV schreibt standardmäßig direkt in den Ordner der WebDAV-URL; der
  frühere automatische Unterordner `backups` entfällt. Google Drive legt
  weiterhin automatisch einen Ordner `backups` an.
- Aufbewahrung (`keep_last`) direkt in der Weboberfläche einstellbar
- Zielkopien und Home-Assistant-Backups können in der Weboberfläche direkt
  gelöscht werden; Zielkopien ohne lokales Backup bleiben zur manuellen
  Löschung sichtbar
- Manuelles „Jetzt spiegeln“ lädt auch bereits gespiegelte Backups erneut hoch

## 0.2.0

- Manueller Test-Button über die eigene Weboberfläche (Ingress-Panel):
  neuestes Backup oder ein bestimmtes Backup sofort spiegeln, Wartezeit
  überspringen
- Status der Spiegelung pro Backup und Ziel in der Weboberfläche sichtbar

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
