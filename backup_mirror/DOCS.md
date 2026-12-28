# Backup Mirror – Dokumentation

**Kurz gesagt:** Das Add-on beobachtet die fertigen Backups von Home Assistant
über die Supervisor-API und kopiert jedes neue Backup nach einer Wartezeit
(Standard: 20 Minuten) gestückelt auf die konfigurierten Ziele. Es werden keine
Backups erstellt und keine lokalen Backups gelöscht.

> In Home Assistant 2026 heißen Add-ons in der Oberfläche teilweise „Apps“. Die
> Konfigurationsdateien und Optionen funktionieren unverändert.

## 1. Funktionen

- Erkennt neue Backups automatisch über die Supervisor-Backup-API. Die
  Speicherpfade und Backup-Zeiten müssen nicht von Hand eingetragen werden.
- Wartet standardmäßig **20 Minuten nach Erkennung des fertigen Backups** und
  spiegelt es dann.
- Unterstützt **mehrere Ziele** gleichzeitig (z. B. OpenCloud und Google
  Drive oder zwei WebDAV-Server).
- Lädt in kleinen Paketen hoch:
  - Google Drive: wiederaufnehmbarer Upload (resumable upload), eine einzelne
    `.tar`-Datei
  - OpenCloud: TUS-Upload, eine einzelne `.tar`-Datei
  - Sonstige WebDAV-Server: Chunk-Ordner mit Manifest; ein
    Wiederherstellungs-Tool ist enthalten
- Bei WebDAV wird standardmäßig **direkt in den Ordner der angegebenen
  WebDAV-URL** geschrieben. Ein Unterordner kann optional über `folder`
  gesetzt werden. Bei Google Drive wird automatisch der Ordner `backups`
  angelegt und wiederverwendet.
- Optional: Behält pro Ziel nur die letzten N Kopien und löscht ältere
  **externe** Kopien. Lokale Home-Assistant-Backups bleiben unberührt.
- Wiederholt fehlgeschlagene Uploads automatisch mit wachsendem Abstand
  (1 Minute, 2, 4, … bis maximal 1 Stunde).
- Zugangsdaten werden nicht benötigt, um auf die Backup-API zuzugreifen: Das
  Add-on nutzt den von Home Assistant bereitgestellten Supervisor-Token.
- Keine Zugangsdaten für die Backup-API nötig; die Konfiguration läuft über
  die normale Add-on-Ansicht, Testen/Aufbewahrung/Löschen über ein
  Ingress-Panel.

## 2. Voraussetzungen

- Home Assistant OS oder Home Assistant Supervised mit Supervisor
- 64-Bit-Architektur (`aarch64` oder `amd64`); 32-Bit-Systeme werden nicht
  unterstützt
- Internetzugang des Add-ons zum jeweiligen Ziel
- Ausreichend freier Platz im Add-on-Datenverzeichnis (`/data`): Das Add-on
  lädt das Backup zuerst lokal, bevor es hochgeladen wird. Der Platzbedarf
  entspricht ungefähr der Größe des größten zu spiegelnden Backups.
- Für WebDAV: ein Konto mit Schreibrechten. Bei OpenCloud/Nextcloud empfiehlt
  sich ein App-Passwort/Token statt des Hauptpassworts.
- Für Google Drive: ein Google-Konto und ein eigenes Google-Cloud-Projekt für
  OAuth (siehe Abschnitt 6).

Home Assistant selbst muss die Backups erzeugen. Das Add-on spiegelt nur, was
in der Backup-Liste von Home Assistant erscheint.

## 3. Installation

### Variante A: Als GitHub-Repository (empfohlen, wenn du es auf GitHub ablegst)

1. Den Inhalt dieses Repositorys in ein eigenes GitHub-Repository hochladen.
   `repository.yaml` muss im Wurzelverzeichnis liegen, der Ordner
   `backup_mirror/` daneben.
2. In Home Assistant: **Einstellungen → Add-ons (Apps) → Add-on-Store**.
3. Oben rechts auf die drei Punkte → **Repositories** → die GitHub-URL deines
   Repositorys eintragen und speichern.
4. **Backup Mirror** installieren und starten. Das Add-on wird lokal gebaut;
   der erste Start kann einige Minuten dauern.

### Variante B: Lokal ohne GitHub

1. Den **inneren Ordner** `backup_mirror/` (nicht das Repository-Wurzelverzeichnis)
   in den lokalen Add-on-Ordner von Home Assistant kopieren:
   - aktuelle Versionen: `/local_apps/backup_mirror/`
   - ältere Versionen: `/addons/backup_mirror/`

   Der einfachste Weg ist meist der Samba-Share `local_apps` bzw. der SSH-Add-on.
2. In Home Assistant: **Einstellungen → Add-ons (Apps) → Add-on-Store**, oben
   rechts die drei Punkte → **Nach Updates suchen**. Unter „Lokale Add-ons“
   sollte **Backup Mirror** erscheinen.
3. Installieren und starten. Auch hier wird das Image lokal gebaut.

Das Add-on deklariert selbst:

```yaml
hassio_api: true
hassio_role: backup
```

Damit darf es Backups über die Backup-API des Supervisors lesen, herunterladen
und löschen. Es werden keine Home-Assistant-Benutzerdaten oder Long-Lived-Tokens
benötigt.

## 3.1 Weboberfläche: Testen, Aufbewahrung und Löschen

Das Add-on hat eine kleine Weboberfläche (Ingress-Panel **Backup Mirror** in
der linken Seitenleiste, falls aktiviert, sonst Button **Öffnen** auf der
Add-on-Seite):

- **Neuestes Backup jetzt spiegeln** – startet sofort den Upload des neuesten
  Backups auf alle konfigurierten Ziele und überspringt die Wartezeit.
- **Jetzt spiegeln** in einer Tabellenzeile – spiegelt genau dieses Backup
  sofort, auch wenn es bei der Erstinstallation als „alt“ eingestuft und
  ignoriert wurde, oder lädt es erneut hoch.
- **Aufbewahrung:** Anzahl der Backups pro Ziel, die behalten werden, direkt
  in der Weboberfläche ändern. Der Wert wird in der Add-on-Datenbank gespeichert
  und überlebt Neustarts; `keep_last` in der Add-on-Konfiguration ist der
  Startwert. Wird die Konfiguration später geändert, gilt wieder der dort
  eingetragene Wert.
- **Ziel löschen** bei einem Backup – löscht nur die Kopie auf dem jeweiligen
  Ziel. Die lokale Home-Assistant-Sicherung bleibt erhalten.
- **HA-Backup löschen** – löscht das Backup in Home Assistant selbst. Das kann
  nicht rückgängig gemacht werden; Zielkopien bleiben bestehen und werden
  danach als „nur Zielkopie“ weiter angezeigt, sodass sie einzeln gelöscht
  werden können.
- Die Tabelle zeigt bis zu 200 Backups (neueste zuerst) mit Datum, Größe und
  dem Status pro Ziel (gespiegelt / ausstehend / Fehler / gelöscht) samt
  relativem Zielpfad und aktualisiert sich alle 4 Sekunden.

Der Test-Button funktioniert nur, wenn mindestens ein Ziel konfiguriert ist;
sonst erscheint ein Hinweis. Der manuelle Start wird wie ein normaler Upload
behandelt: Fehlschläge werden mit Backoff wiederholt, und die Aufbewahrung
(`keep_last`) gilt danach ebenfalls.

## 4. Konfiguration

Die Konfiguration erfolgt in der Add-on-Ansicht unter **Konfiguration**. Je
nach Home-Assistant-Version gibt es dort einen Formular- oder YAML-Editor.
Die Optionen im Überblick:

| Option | Standard | Bedeutung |
| --- | --- | --- |
| `destinations` | leer | Liste der Ziele. Mindestens ein Ziel eintragen. |
| `delay_minutes` | `20` | Wartezeit nach Erkennung des fertigen Backups, bis der Upload beginnt. `0` = sofort. |
| `poll_seconds` | `30` | Abstand, in dem die Backup-Liste beim Supervisor abgefragt wird. |
| `chunk_size_mb` | `8` | Größe der Upload-Pakete in MiB. Für OpenCloud/TUS werden intern höchstens 8 MiB verwendet. |
| `keep_last` | `10` | Pro Ziel werden die letzten N erfolgreich gespiegelten Backups behalten. `0` = alle behalten. Auch in der Weboberfläche einstellbar. |
| `sync_existing` | `false` | `true`: Bereits vorhandene Backups werden (nach)gespiegelt. `false`: Nur neue Backups. |
| `log_level` | `info` | `debug`, `info`, `warning` oder `error`. |

### Zieltyp WebDAV

| Feld | Pflicht | Bedeutung |
| --- | --- | --- |
| `name` | ja | Eindeutiger Anzeigename, z. B. `opencloud` |
| `type` | ja | `webdav` |
| `url` | ja | WebDAV-URL. Wenn nur der Host angegeben wird, probiert das Add-on typische Pfade. |
| `username` | nein | WebDAV-Benutzername |
| `password` | nein | Passwort oder App-Token (empfohlen) |
| `folder` | nein | Optionaler Unterordner relativ zur WebDAV-Basis. Leer/weggelassen = direkt in den Ordner der WebDAV-URL. Verschachtelung wie `backups/homeassistant` ist möglich. |
| `verify_tls` | nein | Standard `true`. Bei selbstsigniertem Zertifikat vorsichtig auf `false` setzen. |

### Zieltyp Google Drive

| Feld | Pflicht | Bedeutung |
| --- | --- | --- |
| `name` | ja | Eindeutiger Anzeigename, z. B. `google-drive` |
| `type` | ja | `gdrive` |
| `folder` | nein | Name des Zielordners, Standard `backups`. Ein einzelner Ordnername, kein Pfad. |
| `client_id` | ja | OAuth-Client-ID aus der Google Cloud Console |
| `client_secret` | ja | OAuth-Client-Secret |
| `refresh_token` | ja | Refresh-Token aus `tools/google_oauth.py` |

### Beispiel: OpenCloud

```yaml
destinations:
  - name: opencloud
    type: webdav
    url: "https://cloud.example.com/remote.php/dav/spaces/DEINE-SPACE-ID/"
    username: "laurens"
    password: "DEIN-APP-TOKEN"
    # folder: "backups"   # optional; weglassen = direkt in den Ordner der URL
    verify_tls: true

delay_minutes: 20
poll_seconds: 30
chunk_size_mb: 8
keep_last: 10
sync_existing: false
log_level: info
```

Wenn du nur die Serveradresse einträgst (z. B. `https://cloud.example.com`),
probiert das Add-on automatisch unter anderem diese Pfade:

- `/remote.php/webdav/`
- `/remote.php/dav/files/<username>/`
- `/webdav/`
- `/dav/`

Für OpenCloud-Spaces und Nextcloud-Benutzerordner ist die **vollständige
WebDAV-URL** aus dem Info-Panel die zuverlässigste Variante.

### Beispiel: Google Drive

```yaml
destinations:
  - name: google-drive
    type: gdrive
    folder: "backups"
    client_id: "DEINE-CLIENT-ID"
    client_secret: "DEIN-CLIENT-SECRET"
    refresh_token: "DEIN-REFRESH-TOKEN"

delay_minutes: 20
poll_seconds: 30
chunk_size_mb: 8
keep_last: 10
sync_existing: false
log_level: info
```

### Mehrere Ziele

```yaml
destinations:
  - name: opencloud
    type: webdav
    url: "https://cloud.example.com/remote.php/dav/spaces/DEINE-SPACE-ID/"
    username: "laurens"
    password: "APP-TOKEN"

  - name: google-drive
    type: gdrive
    folder: "backups"
    client_id: "CLIENT-ID"
    client_secret: "CLIENT-SECRET"
    refresh_token: "REFRESH-TOKEN"

  - name: zweiter-server
    type: webdav
    url: "https://backup.example.net/dav/"
    username: "backup"
    password: "PASSWORT"
    folder: "homeassistant"

delay_minutes: 20
chunk_size_mb: 8
keep_last: 10
sync_existing: false
```

Die Ziele werden nacheinander verarbeitet. Fällt ein Ziel aus, laufen die
anderen Ziele weiter.

## 5. OpenCloud / Nextcloud / WebDAV einrichten

1. In OpenCloud/Nextcloud die WebDAV-Informationen für den gewünschten Space
   bzw. Ordner anzeigen und die **vollständige WebDAV-URL** kopieren. Bei
   OpenCloud findest du sie im Info-Panel (ggf. muss in den Kontoeinstellungen
   „Show WebDAV info in details view“ aktiviert werden).
2. Einen App-Token/App-Passwort für das Add-on anlegen, falls möglich.
3. Im Add-on ein Ziel vom Typ `webdav` eintragen. Die Backups landen direkt im
   Ordner der WebDAV-URL. Ein Unterordner kann optional über `folder` gesetzt
   werden; er wird automatisch angelegt bzw. wiederverwendet.
4. Nach dem Speichern/Neustart die Add-on-Logs beobachten. Beim ersten Upload
   steht dort, ob TUS unterstützt wird.

### Übertragungsmodi

- **OpenCloud mit TUS:** Das Add-on erkennt die TUS-Unterstützung und lädt
  eine einzelne `<datum>_<name>_<slug>.tar` direkt in den Zielordner (bzw.
  optional in den `folder`-Unterordner) hoch. Die Daten werden trotzdem in
  mehreren kleinen PATCH-Anfragen übertragen. Bricht eine Anfrage ab, fragt
  das Add-on den gespeicherten Offset ab und macht weiter.
- **Andere WebDAV-Server:** Können sie keine serverseitige Zusammenführung,
  legt das Add-on pro Backup einen Ordner direkt im Zielordner an:

  ```text
  20260131-030000_Nachtbackup_abc123/
    manifest.json
    part-00000.bin
    part-00001.bin
    ...
  ```

  Das Manifest enthält Größe, SHA-256, Chunk-Größen und Chunk-Prüfsummen.
  Zum Wiederherstellen wird das mitgelieferte Tool
  `tools/restore_from_webdav.py` verwendet (siehe Abschnitt 7).

### Cloudflare und Request-Größen

Der Standard von 8 MiB pro Paket bleibt deutlich unter den üblichen
Request-Limits (z. B. 100 MB bei Cloudflare). Größere Werte für
`chunk_size_mb` sind möglich, können aber bei proxied WebDAV-Servern zu
HTTP 413 führen. Bei OpenCloud/TUS begrenzt das Add-on die Chunks zusätzlich
auf 8 MiB.

## 6. Google Drive einrichten

Das Add-on nutzt die Google Drive API mit dem OAuth-Scope
`https://www.googleapis.com/auth/drive.file`. Dieser Scope erlaubt dem Add-on
nur Zugriff auf Dateien und Ordner, die es selbst erstellt hat. Der Ordner
`backups` wird im My-Drive-Wurzelverzeichnis automatisch angelegt und beim
nächsten Start wiedergefunden. Fremde Dateien kann das Add-on mit diesem
Scope nicht lesen oder löschen. Ein bereits manuell in Google Drive angelegter
Ordner `backups` ist für den Scope unsichtbar; das Add-on legt dann seinen
eigenen Ordner mit diesem Namen an (Google Drive erlaubt doppelte Namen).

### Google-Cloud-Projekt vorbereiten

1. In der **Google Cloud Console** ein Projekt anlegen oder auswählen.
2. Unter **APIs & Dienste → Bibliothek** die **Google Drive API** aktivieren.
3. Unter **APIs & Dienste → OAuth-Zustimmungsbildschirm**:
   - Nutzertyp **Extern**
   - App-Name, Support-E-Mail und Entwickler-E-Mail eintragen
   - Unter **Testnutzer** dein Google-Konto hinzufügen
   - Unter **Datenzugriff** den Scope
     `https://www.googleapis.com/auth/drive.file` hinzufügen
4. Unter **APIs & Dienste → Anmeldedaten → Anmeldedaten erstellen →
   OAuth-Client-ID** den Anwendungstyp **Desktop-App** wählen.
   Client-ID und Client-Secret notieren.

### Refresh-Token erzeugen

Auf einem PC mit Python 3 (das Skript benötigt keine zusätzlichen Pakete):

```bash
python tools/google_oauth.py --client-id "DEINE-CLIENT-ID" --client-secret "DEIN-CLIENT-SECRET"
```

Das Skript öffnet den Browser, wartet auf die Freigabe über
`http://127.0.0.1:8765/` und gibt anschließend die Add-on-Konfiguration aus.
Dabei wird PKCE verwendet. Den ausgegebenen Refresh-Token in die
Add-on-Konfiguration übernehmen.

Wenn der Port belegt ist, `--port 8766` verwenden. Mit `--no-browser` gibt das
Skript nur die URL aus; die Weiterleitung muss dann trotzdem den PC erreichen,
auf dem das Skript läuft.

> **Wichtig – 7-Tage-Ablauf:** Solange die OAuth-App im
> Google-Cloud-Zustimmungsbildschirm den Status **Testing** hat, laufen
> Refresh-Tokens nach 7 Tagen ab. Für einen dauerhaften, unbeaufsichtigten
> Betrieb die App auf **In Produktion** veröffentlichen. Für die private
> Nutzung mit dem eigenen Konto kann die App unverifiziert bleiben; Google
> zeigt dann beim Anmelden eine Warnung. Der Scope `drive.file` bleibt auf
> die vom Add-on erstellten Dateien beschränkt.
>
> Bei einem abgelaufenen Token erscheint im Add-on-Log ein Hinweis auf
> `invalid_grant`. Dann `tools/google_oauth.py` erneut ausführen und den
> Refresh-Token aktualisieren.

## 7. Wiederherstellen

### Einzelne `.tar`-Datei (Google Drive oder OpenCloud/TUS)

1. Die `.tar`-Datei aus Google Drive bzw. vom WebDAV-Server herunterladen.
   Der Dateiname lautet z. B.
   `20260131-030000_Nachtbackup_abc123.tar`.
2. In Home Assistant: **Einstellungen → System → Backups** → drei Punkte →
   **Backup hochladen** und die Datei auswählen.
3. Das Backup in der Liste auswählen und wiederherstellen.

Das Add-on verändert den Backup-Inhalt nicht. Passwortgeschützte Backups
benötigen beim Wiederherstellen weiterhin das ursprüngliche Backup-Passwort.

### Chunk-Ordner (Fallback bei einfachen WebDAV-Servern)

Das Tool `tools/restore_from_webdav.py` lädt alle Chunks, prüft die
SHA-256-Prüfsummen und setzt sie zu einer `.tar`-Datei zusammen. Benötigt wird
Python 3 mit dem Paket `requests` (`pip install requests`).

```bash
# Vorhandene Snapshots auflisten
python tools/restore_from_webdav.py \
  --url "https://backup.example.net/remote.php/dav/files/backup/" \
  --username "backup" --folder "backups" --list

# Einen Snapshot wiederherstellen
python tools/restore_from_webdav.py \
  --url "https://backup.example.net/remote.php/dav/files/backup/" \
  --username "backup" --folder "backups" \
  --name "20260131-030000_Nachtbackup_abc123" \
  --output "nachtbackup.tar"
```

- Das Passwort wird bei Bedarf abgefragt oder kann über die Umgebungsvariable
  `WEBDAV_PASSWORD` gesetzt werden.
- Bei selbstsigniertem TLS-Zertifikat `--insecure` ergänzen (nur für vertrauenswürdige
  Server verwenden).
- Wenn die Backups direkt im Ordner der WebDAV-URL liegen (Standard), `--folder ""`
  verwenden. Für einen konfigurierten Unterordner dessen Namen angeben.
- Die Ausgabedatei wird nicht überschrieben, wenn sie bereits existiert.
- Anschließend die erzeugte `.tar`-Datei wie oben in Home Assistant hochladen.

Bei Google Drive und OpenCloud/TUS ist das Tool nicht nötig; dort liegt bereits
eine einzelne `.tar`-Datei.

## 8. Ablauf im Detail

1. Das Add-on fragt alle `poll_seconds` die Backup-Liste beim Supervisor ab.
2. Neue Backups werden in einer lokalen SQLite-Datenbank unter `/data`
   gespeichert. Die Wartezeit beginnt, sobald das **fertige** Backup in der
   Liste erscheint. Standardmäßig wird es 20 Minuten später gespiegelt.
3. Zur geplanten Zeit lädt das Add-on das Backup über die Supervisor-API
   herunter und berechnet eine SHA-256-Prüfsumme.
4. Danach wird es nacheinander auf alle konfigurierten Ziele hochgeladen.
   Bricht ein Upload ab, wird er mit Backoff wiederholt; andere Ziele werden
   dadurch nicht blockiert.
5. Nach einem erfolgreichen Upload wird die Retention angewendet: Pro Ziel
   werden die neuesten `keep_last` erfolgreich gespiegelten Backups behalten.
   Ältere, vom Add-on verwaltete Kopien auf diesem Ziel werden gelöscht.
   Der Wert kann in der Weboberfläche geändert werden.
6. Temporäre Dateien werden nach dem Durchlauf entfernt.

### Manuell löschen in der Weboberfläche

- **Ziel löschen** entfernt nur die jeweilige Kopie auf dem externen Ziel.
  Das Home-Assistant-Backup bleibt erhalten. Die Kopie wird als „gelöscht“
  markiert und zählt nicht mehr zur Aufbewahrung.
- **HA-Backup löschen** entfernt das Backup in Home Assistant. Diese Aktion ist
  endgültig. Bereits gespiegelte Zielkopien bleiben bestehen und erscheinen in
  der Weboberfläche als „nur Zielkopie“, bis sie dort einzeln gelöscht werden.
- **Jetzt spiegeln** setzt die Zielkopien des Backups auf „ausstehend“ und
  lädt sie erneut hoch. Das ist praktisch zum Testen, nach einem manuellen
  Löschen oder nach Änderungen am Zielordner.

### Erstinstallation und `sync_existing`

- `sync_existing: false` (Standard): Backups, die beim ersten Start bereits
  vorhanden sind, werden **nicht** gespiegelt. Nur danach neu erscheinende
  Backups werden kopiert.
- `sync_existing: true`: Bereits vorhandene Backups werden beim ersten
  Durchlauf sofort gespiegelt.
- Wird `sync_existing` später von `false` auf `true` gestellt, werden die
  bisher ignorierten vorhandenen Backups nachgeholt.

### Retention

- `keep_last` gilt **pro Ziel** und kann in der Weboberfläche oder in der
  Add-on-Konfiguration gesetzt werden.
- Es zählt nur, was das Add-on erfolgreich gespiegelt und in seiner
  Zustandsdatenbank vermerkt hat.
- Manuell auf dem Ziel abgelegte Dateien werden nicht angefasst.
- Lokale Backups in Home Assistant werden nicht gelöscht.
- Wird die Add-on-Zustandsdatenbank gelöscht, kann das Add-on alte externe
  Kopien nicht mehr automatisch zuordnen. Sie werden dann nicht mehr
  automatisch aufgeräumt.
- `keep_last: 0` deaktiviert die automatische Aufräumfunktion.

## 9. Fehlersuche

| Symptom | Ursache / Lösung |
| --- | --- |
| Keine neuen Uploads nach der Installation | Standardmäßig werden nur neue Backups gespiegelt. `sync_existing: true` setzen und Add-on neu starten oder auf das nächste Backup warten. |
| „HTTP 403“ beim Zugriff auf `/backups` | `hassio_api: true` und `hassio_role: backup` in `config.yaml` prüfen; Add-on neu installieren/neu bauen. |
| „WebDAV-Basis-URL konnte nicht erkannt werden“ | Vollständige WebDAV-URL aus dem Info-Panel des Servers verwenden. Bei Nextcloud/OpenCloud ist die URL mit Benutzer- bzw. Space-Pfad zuverlässiger als nur der Hostname. |
| „Anmeldung fehlgeschlagen“ (401/403) | Benutzername/App-Token prüfen. Bei OpenCloud/Nextcloud ggf. Basic Auth für WebDAV aktivieren. |
| HTTP 413 oder Upload bricht bei großen Dateien ab | `chunk_size_mb` verkleinern, z. B. auf 4. Bei OpenCloud/TUS werden intern ohnehin höchstens 8 MiB verwendet. |
| Google Drive: `invalid_grant` | Refresh-Token abgelaufen oder widerrufen. `tools/google_oauth.py` erneut ausführen. Bei OAuth-Status „Testing“ nach 7 Tagen erneut nötig; dauerhaft auf „In Produktion“ umstellen. |
| Google Drive: Ordner wird doppelt angelegt | Der Scope `drive.file` sieht nur Dateien, die mit demselben Google-Cloud-Projekt/derselben OAuth-App erstellt wurden. Ein neues Projekt oder ein widerrufener Zugriff kann zu einem neuen Ordner führen. |
| Upload startet nicht genau 20 Minuten nach dem Backup-Start | Die Wartezeit beginnt, wenn das **fertige** Backup in der Supervisor-Liste erscheint, nicht beim Start der Backup-Erstellung. |
| Add-on-Logs zeigen UTC-Zeiten | Die Log-Zeitstempel und geplanten Zeiten werden in UTC angegeben; Home Assistant zeigt Backups in lokaler Zeit. |
| Wenig Speicher | Das Add-on lädt jedes Backup vor dem Upload nach `/data/tmp`. Platz für das größte Backup freihalten. |

Die Logs findest du in der Add-on-Ansicht unter **Log**. Für mehr Details
temporär `log_level: debug` setzen.

## 10. Sicherheit und Grenzen

- Das Add-on benötigt nur die Supervisor-Rolle `backup`; es erhält keinen
  Zugriff auf Home-Assistant-Benutzerkonten. Über die Supervisor-API darf es
  Backups lesen, herunterladen und löschen.
- Das Löschen eines HA-Backups in der Weboberfläche ist endgültig. Vorher
  prüfen, ob eine Zielkopie vorhanden ist.
- Zugangsdaten stehen in der Add-on-Konfiguration. Home Assistant speichert
  sie in `/data/options.json`. Die Home-Assistant-Instanz und ihre Backups
  entsprechend schützen.
- Für OpenCloud/Nextcloud möglichst App-Tokens mit begrenztem Umfang statt
  des Hauptpassworts verwenden.
- Google Drive nutzt bewusst `drive.file` (nur vom Add-on erstellte Dateien).
- TLS-Zertifikate werden standardmäßig geprüft. `verify_tls: false` nur bei
  selbstsignierten Servern im eigenen Netz verwenden.
- Das Add-on verschlüsselt Backups nicht zusätzlich. Passwortgeschützte
  Home-Assistant-Backups bleiben verschlüsselt, wie sie sind.
- Sehr große Backups benötigen entsprechend Zeit und temporären Speicher.
  Der Upload läuft chunkweise, aber das komplette Backup wird vorher lokal
  zwischengespeichert.
- Der erste Start baut das Image lokal und benötigt dafür Internetzugang.
- Die Add-on-Zustandsdatenbank liegt unter `/data/backup_mirror.sqlite3`.
  Sie enthält Backup-Metadaten und den Status der Spiegelungen, aber keine
  Backup-Inhalte.
