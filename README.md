# eegabrechnung Backup & Replikation

Eigenständige Docker-Appliance für [eegabrechnung](https://github.com/lutzerb/eegabrechnung-public):

- **Backup**: je EEG der JSON-Export der App, die komplette Datenbank (`pg_dump`), die Docker-Volumes (Rechnungs-PDFs, Dokumente, Kampagnen-Anhänge, Prognosemodelle, Caddy-Zertifikate) und die App-Konfiguration (`.env`, Compose-Dateien, Caddyfile, `secrets/`).
- **Ziele**: lokal plus beliebig viele externe Ziele – SFTP/SSH, SMB/NAS, S3-kompatibel, lokal gemountete Laufwerke –, optional clientseitig verschlüsselt, mit Aufbewahrung nach Tag/Woche/Monat/Jahr.
- **Replikation**: jede EEG wird regelmäßig per Export → Restore in eine Standby-Abrechnungsinstanz übertragen und danach gegengeprüft.
- **Websites**: Webspace der Energiegemeinschaften beim Provider per FTP, FTPS oder SFTP sichern; einzelne Dateien, Verzeichnisse oder die ganze Website aus jedem Stand zurückspielen.
- **Mehrere Mandanten**: beliebig viele Produktiv-Instanzen (je Organisation eine eegabrechnung) sichern, prüfen und jeweils in eine Standby-Instanz übertragen.
- **Mitglieder & Zählpunkte**: Übersicht aller inaktiven Mitglieder und nicht aktiven Zählpunkte mit Grund (Datenfreigabe ausständig oder abgelehnt, Ablehnung durch den Netzbetreiber, kein Smart Meter, nicht angemeldet, abgemeldet …).
- **Weitere Container**: zusätzliche Container auf dem Rechner (z. B. eine Prognose-App) werden erkannt und lassen sich per Haken mitsichern – Volumes, Compose-Konfiguration und Datenbank-Dump.
- **Prüfungen & Routineaufgaben**: regelmäßige Kontrolle der eegabrechnung-Instanz (EDA-Worker, EDA-Fehler, Aktualität und Vollständigkeit der Messdaten, Abrechnung der Vorperiode, Container, Speicherplatz) und Auslösen von Routineaufgaben (EDA-Postfach abrufen, fehlende Messdaten anfordern, Abrechnungsentwurf anlegen).
- **Übersichtszeichnung**: wird automatisch aus der Konfiguration erzeugt und zeigt, wer mit wem spricht und wohin gesichert wird – eingefärbt nach dem letzten Ergebnis.
- **Weboberfläche**: Status, Verlauf mit Protokoll, „Jetzt starten“, Verbindungstest, Download einzelner Sicherungen, Wiederherstellen einzelner EEGs, der Datenbank, Daten, Konfiguration und weiterer Container (mit automatischer Sicherheitskopie vorher), Konfiguration.
- **Benachrichtigung** per E-Mail, Webhook und Healthcheck-Ping (z. B. healthchecks.io).

Die Appliance kann auf einem beliebigen Rechner laufen (eigener Host, NAS mit Docker, Standby-Rechner, VPS). Sie erreicht die eegabrechnung-Instanzen per SSH: Tunnel zur API (die nur auf `127.0.0.1:8101` lauscht) und `docker`-Befehle für Datenbank und Volumes.

```
             SSH (Tunnel + docker)                         SSH (Tunnel)
 Produktion ◄──────────────────────── Appliance ─────────────────────────► Standby
 eegabrechnung                        /data/backups  ──► NAS / SFTP / S3     eegabrechnung
```

![Übersicht mit Status aller Bereiche und automatisch erzeugter Verbindungszeichnung](docs/screenshots/uebersicht.png)

<sub>Alle Screenshots mit Beispieldaten.</sub>

## Was ist wo gesichert?

| Inhalt | EEG-Export (App) | DB-Dump | Volumes | Konfig |
|---|:-:|:-:|:-:|:-:|
| EEG-Einstellungen (Preise, Rechnungsnummern, SEPA, DATEV) | ✓ | ✓ | | |
| Mitglieder, Zählpunkte, Tarifpläne, Abrechnungsläufe | ✓ | ✓ | | |
| Rechnungen (Kopfdaten) | ✓ | ✓ | | |
| Rechnungspositionen (`invoice_lines`) | – | ✓ | | |
| Rechnungs-PDFs | – | | ✓ | |
| Mehrfachteilnahmen, Messwerte | ✓ | ✓ | | |
| EA-Buchhaltung, EDA-Prozesse/-Nachrichten, Zusatzzähler, Onboarding, Kampagnen, E-Mail-Protokoll, Empfehlungen, SEPA-Mandatshistorie | – | ✓ | (Anhänge) | |
| Benutzer, Organisationen, Domains, API-Schlüssel | – | ✓ | | |
| Mail-/EDA-Zugangsdaten (verschlüsselt) | – | ✓ | | Schlüssel in `.env` |
| `.env` (JWT_SECRET, CREDENTIAL_ENCRYPTION_KEY …), Compose, Caddyfile | | | | ✓ |

Der EEG-Export der App enthält also **nicht** die ganze Datenbank. Für eine Standby-Abrechnung reicht er (Stammdaten, Tarife, Rechnungen, Messwerte); für eine vollständige Wiederherstellung nach einem Totalausfall ist der **DB-Dump zusammen mit der `.env`** maßgeblich – ohne den `CREDENTIAL_ENCRYPTION_KEY` aus der `.env` sind die gespeicherten Mail-/EDA-Zugangsdaten nicht mehr lesbar.

## Installation

```bash
# auf einem eigenen Dateisystem, nicht unter /srv neben eegabrechnung (siehe unten)
git clone <dieses-repo> /mnt/backup/eegabrechnung-backup     # oder ZIP entpacken
cd /mnt/backup/eegabrechnung-backup
cp .env.example .env            # UI_PASSWORD und Passwörter setzen (siehe unten)
docker compose up -d --build
```

### Eigenes Dateisystem

Läuft die Appliance auf demselben Host wie eegabrechnung (`/srv/eegabrechnung`), muss sie mit ihren Sicherungen auf einem **eigenen Dateisystem** liegen – eigene Platte, eigene Partition oder USB-/NAS-Laufwerk, nicht einfach ein Verzeichnis daneben. Sonst gilt:

- Fällt die Platte aus oder wird das Dateisystem beschädigt, sind Abrechnung **und** Sicherungen weg.
- Läuft das Backup die Platte voll, steht auch die Postgres-Datenbank der Abrechnung.

Entscheidend ist `DATA_PATH` in der `.env` (dort liegen Konfiguration, SSH-Schlüssel und `backups/`), z. B. `DATA_PATH=/mnt/backup/eegabrechnung-backup/data`. Prüfen:

```bash
df /srv/eegabrechnung /mnt/backup/eegabrechnung-backup/data   # "Filesystem" muss verschieden sein
```

Unabhängig davon sollte mindestens ein externes Ziel (NAS, SFTP, S3) konfiguriert sein – eine Kopie auf demselben Rechner schützt nicht gegen Diebstahl, Brand oder Überspannung.

Weboberfläche: `http://127.0.0.1:9980` (Benutzer `admin`, Passwort aus `.env`). Für Zugriff aus dem LAN `BIND_ADDR=0.0.0.0` setzen.

### 1. Backup-Benutzer auf den eegabrechnung-Hosts

Auf Produktions- und Standby-Host (einmalig, als root):

```bash
adduser --disabled-password --gecos "" eegbackup
usermod -aG docker eegbackup           # für pg_dump, Volumes, Versionsabfrage
install -d -m 700 -o eegbackup -g eegbackup /home/eegbackup/.ssh
# öffentlichen Schlüssel aus der Weboberfläche (Konfiguration → SSH-Schlüssel) eintragen:
echo "ssh-ed25519 AAAA… eegabrechnung-backup" >> /home/eegbackup/.ssh/authorized_keys
chown eegbackup: /home/eegbackup/.ssh/authorized_keys
```

Weitere Rechte sind nicht nötig: Die Appliance findet eegabrechnung selbst über Docker (Compose-Verzeichnis, Projektname, Postgres-Container – bei WiEnergy z. B. `/srv/eegabrechnung/app`, Projekt `app`). Dateien, die nur root lesen darf (etwa `.env`), und die Datenverzeichnisse liest sie über einen kurzlebigen Hilfscontainer.

Gesichert werden alle Docker-Volumes **und** beschreibbaren Verzeichnis-Mounts der eegabrechnung-Container (z. B. `/srv/eegabrechnung/data`) – ohne das Postgres-Datenverzeichnis (dafür gibt es den Datenbank-Dump), ohne Docker-Socket und ohne schreibgeschützte Konfigurationsdateien (die stecken im Konfigurationsarchiv).

Hinweis: Mitglied der `docker`-Gruppe zu sein entspricht praktisch root-Rechten. Wer das nicht will, schaltet in der Konfiguration unter „Erweitert“ **docker nur mit sudo ausführen** ein und erlaubt in `/etc/sudoers.d/` gezielt nur die benötigten `docker ps/volume ls/exec/run`-Aufrufe.

### 2. API-Benutzer in eegabrechnung

In beiden Instanzen einen eigenen Benutzer mit Rolle **admin** anlegen (z. B. `backup@eeg-wienergy.at`). Der Export ist für jeden Benutzer mit EEG-Zugriff möglich, der Restore in der Standby nur für Admins. Die Appliance sieht alle EEGs der Organisation dieses Benutzers.

Läuft eegabrechnung auf **demselben Rechner** wie die Appliance, verbindet sich die Appliance trotzdem per SSH – an die Adresse `host.docker.internal` (der Rechner selbst). Der SSH-Dienst muss dafür auch Verbindungen aus dem Docker-Netz annehmen (Standard bei Debian; bei aktiver Firewall z. B. `ufw allow from 172.16.0.0/12 to any port 22`).

### 3. Konfiguration

Die Seite **Konfiguration** ist ein Formular mit Schaltern und Auswahlknöpfen – ohne Dateibearbeitung:

1. **eegabrechnung (Produktion)**: „auf diesem Rechner“ oder „auf einem anderen Rechner“, SSH-Benutzer, Verzeichnis, Benutzer in eegabrechnung.
2. **Backup**: Zeitplan (täglich / mehrmals täglich / wöchentlich), was gesichert wird, Aufbewahrung.
3. **Speicherorte**: NAS, SFTP, S3 oder Laufwerk hinzufügen, optional verschlüsselt.
4. **Standby-Abrechnung**, 5. **Websites**, 6. **Benachrichtigung** – jeweils mit Ein/Aus-Schalter.

Danach **Speichern** und **Verbindung testen**. Für Fachleute gibt es zusätzlich die Expertenansicht (YAML).

![Konfigurationsseite: Passwort-Übersicht und Formular](docs/screenshots/konfiguration.png)

Unter **Verbindungen** prüft „Verbindung testen“ alle eegabrechnung-Instanzen, Speicherorte und Websites auf einmal; das Ergebnis bleibt gespeichert.

![Verbindungstest](docs/screenshots/verbindungen.png)

### 4. Passwörter nur in der `.env`

Passwörter stehen **ausschließlich** in der Datei `.env` neben `docker-compose.yaml`, nie in der Konfiguration. Die Konfigurationsseite zeigt oben, welche Einträge gebraucht werden, ob sie gesetzt sind (grün/rot), und liefert die fehlenden Zeilen zum Kopieren. Die Namen folgen festen Regeln:

| Wofür | Eintrag in `.env` |
|---|---|
| Benutzer in eegabrechnung Produktion / Standby | `PRIMARY_API_PASSWORD`, `STANDBY_API_PASSWORD` |
| Speicherort mit Namen `nas` (NAS/SFTP) | `TARGET_NAS_PASSWORD` |
| Speicherort mit Namen `s3` (S3) | `TARGET_S3_SECRET_KEY` |
| Verschlüsselung der Sicherungen | `BACKUP_ENCRYPT_PASSWORD` (optional `BACKUP_ENCRYPT_SALT`) |
| Website mit Kurznamen `wienergy` | `WEBSITE_WIENERGY_PASSWORD` |
| E-Mail-Versand | `SMTP_PASSWORD` |

Nach jeder Änderung an der `.env`: `docker compose up -d` (der Container liest die `.env` beim Start). Passwörter, die in einer älteren Konfigurationsdatei stehen, werden beim nächsten Speichern entfernt und nicht mehr verwendet.

## Standby-Instanz – wichtig

Die Standby ist eine normale eegabrechnung-Installation auf einem anderen Rechner. Damit sie nichts verschickt und keine Marktkommunikation stört:

- **ohne `--profile eda` starten** – sonst holt der EDA-Worker der Standby Nachrichten aus demselben Postfach ab.
- Kein SMTP für die Standby-EEGs hinterlegen (die Replikation überträgt keine Zugangsdaten; Auto-Abrechnung wird beim Anlegen nicht übernommen).
- **gleiche Version** wie die Produktion betreiben. Die Appliance vergleicht die Git-Stände beider Hosts und warnt bei Abweichung.
- Die Standby nicht öffentlich erreichbar machen (kein Cloudflare-Tunnel, keine Mitgliederportal-Domain).

Bei jeder Replikation werden in der Standby-EEG Mitglieder, Zählpunkte, Tarife, Abrechnungsläufe, Rechnungen, Mehrfachteilnahmen und Messwerte durch den Stand der Produktion **ersetzt**. Änderungen in der Standby gehen beim nächsten Lauf verloren – sie ist eine Lesekopie, bis man im Notfall umschaltet (dann Replikation ausschalten).

![Replikation: Zuordnung der Gemeinschaften und letzte Läufe](docs/screenshots/replikation.png)

Zuordnung Produktion → Standby: feste `mappings` in der Konfiguration, sonst gemerkte Zuordnung, sonst gleichnamige EEG, sonst wird die EEG neu angelegt. Zuordnungen lassen sich in der Übersicht entfernen.

### Grenze 256 MB

eegabrechnung nimmt beim Restore Dateien bis 256 MB an (und lädt sie komplett in den Speicher). Große EEGs mit vielen Jahren 15-Minuten-Werten können darüber liegen. Einstellung „Wenn eine Gemeinschaft zu groß ist“:

- „nicht übertragen“ (Standard): die EEG wird nicht übertragen, der Lauf meldet einen Fehler.
- „ohne Messwerte übertragen“: alles außer Messwerten wird übertragen; die Messwerte der Standby bleiben auf altem Stand.

Das Backup selbst hat keine Grenze (der Export wird gestreamt).

## Wiederherstellen

![Backup: lokale Sicherungen mit Inhalt, Download und Wiederherstellen](docs/screenshots/backup.png)

Unter **Backup** ist jede Sicherung nach Quelle gegliedert: *eegabrechnung* (Datenbank, Daten, Konfiguration), *Gemeinschaften* und jeder *weitere Container*. Neben jeder Zeile steht „Wiederherstellen…“, bei eegabrechnung und bei jedem Container zusätzlich ein Link für alles zusammen. Ziel-Instanz wählen, mit `WIEDERHERSTELLEN` bestätigen – das Protokoll öffnet sich automatisch.

![Wiederherstellen von Datenbank, Daten und Konfiguration](docs/screenshots/wiederherstellen.png)

**Einzelne EEG** (über die App): Gemeinschaften → „Wiederherstellen…“, Instanz wählen, Ziel-EEG-ID angeben oder leer lassen (= neu anlegen). Danach werden die Anzahlen gegengeprüft.

**Datenbank, Daten, Konfiguration, weitere Container** (direkt auf dem Rechner der Instanz, Host-Zugriff nötig):

- **Vorher wird immer der aktuelle Stand gesichert** – unter *Backup → Sicherheitskopien vor Wiederherstellungen* zum Download (im Datenverzeichnis unter `vor-restore/`).
- **Datenbanken werden nicht überschrieben.** Die vorhandene eegabrechnung-Datenbank wird in `<name>_vor_restore_<JJJJMMTT_HHMM>` umbenannt und bleibt im Postgres erhalten; danach wird eine neue, leere Datenbank angelegt und die Sicherung eingespielt. Schlägt das Einspielen fehl, wird automatisch zurückbenannt. Bei weiteren Postgres-Containern werden ebenso alle Datenbanken umbenannt; bei MySQL/MariaDB bleibt der Dump in den Sicherheitskopien.
- Für Datenbank und Daten wird eegabrechnung (ohne Postgres) kurz angehalten und danach wieder gestartet; bei weiteren Containern der jeweilige Container.
- Volumes und Verzeichnisse werden durch den gesicherten Stand ersetzt.
- Konfiguration (`.env`, Compose-Dateien, Caddyfile) wird zurückgeschrieben und gilt nach `docker compose up -d` im Compose-Verzeichnis.
- Die Ziel-Instanz ist wählbar – so lässt sich z. B. eine Sicherung auch auf dem Standby-Rechner einspielen.

![Protokoll einer Wiederherstellung](docs/screenshots/wiederherstellung-protokoll.png)

Alte Datenbank später entfernen, wenn alles passt:

```bash
docker exec -it <postgres-container> psql -U <user> -d template1 -c 'DROP DATABASE "eegabrechnung_vor_restore_20261201_2300"'
```

**Ganze Installation von Hand** (z. B. neuer Server ohne Appliance):

```bash
# 1. Konfiguration auspacken (enthält .env!) und eegabrechnung in derselben Version auschecken
#    Verzeichnis wie in manifest.json unter "compose" → "dir" (bei WiEnergy /srv/eegabrechnung/app)
mkdir -p /srv/eegabrechnung/app && cd /srv/eegabrechnung/app
git clone https://github.com/lutzerb/eegabrechnung-public . && git checkout <app_version aus manifest.json>
tar xzf /pfad/zur/sicherung/<instanz>/config/app-config.tar.gz

# 2. nur Postgres starten und Dump einspielen
docker compose up -d eegabrechnung-postgres
docker compose exec -T eegabrechnung-postgres sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' \
  < /pfad/zur/sicherung/<instanz>/database/eegabrechnung.dump

# 3a. Docker-Volumes zurückspielen (Dateiname = Volume-Name)
for f in /pfad/zur/sicherung/<instanz>/files/*.tar.gz; do
  case "$(basename "$f")" in pfad_*) continue ;; esac
  v=$(basename "$f" .tar.gz); docker volume create "$v"
  docker run --rm -v "$v":/v -v "$(dirname "$f")":/b:ro alpine tar xzf "/b/$(basename "$f")" -C /v
done
# 3b. Verzeichnisse (Dateien pfad_srv_eegabrechnung_data… = /srv/eegabrechnung/data …)
mkdir -p /srv/eegabrechnung/data && tar xzf /pfad/zur/sicherung/<instanz>/files/pfad_srv_eegabrechnung_data.tar.gz -C /srv/eegabrechnung/data

# 4. alles starten
docker compose up -d --build
```

Verschlüsselte Speicherorte mit rclone als `crypt`-Remote und dem `BACKUP_ENCRYPT_PASSWORD` (ggf. `BACKUP_ENCRYPT_SALT`) lesen – dieses Passwort daher zusätzlich sicher außerhalb des Servers aufbewahren.

## Aufbau einer Sicherung

```
/data/backups/2026-12-01T011500Z/
  manifest.json                 Inhalt, Größen, SHA-256, Anzahlen, App-/Schema-Version je Instanz
  <instanz>/                      je Produktiv-Instanz ein Ordner (z. B. primary/), darin:
    eeg/<Name>__<EEG-ID>.json.gz  Export der App je EEG
    database/eegabrechnung.dump   pg_dump (custom format)
    files/<volume>.tar.gz         Docker-Volumes (ohne Postgres-Daten)
    files/pfad_<pfad>.tar.gz      Verzeichnis-Mounts, z. B. pfad_srv_eegabrechnung_data
    config/app-config.tar.gz      .env, Compose-Dateien, Caddyfile, secrets/
    extra/<container>/            weitere Container: inspect.json, Volumes, compose-config.tar.gz, database.sql.gz
```

Nur fehlerfreie Läufe werden auf externe Ziele hochgeladen und dort mit `rclone check` kontrolliert. Fehlerhafte Läufe bleiben lokal, zählen nicht für die Aufbewahrung und werden nach 7 Tagen gelöscht.

## Websites sichern und wiederherstellen

In der Konfiguration unter **Websites** beliebig viele Webauftritte eintragen (Server, Benutzer, Verzeichnis, Ausschlüsse; Passwort als `WEBSITE_<KURZNAME>_PASSWORD` in der `.env`). Die Appliance spiegelt den Webspace nach Zeitplan in einen neuen **Stand** unter `DATA_PATH/websites/<name>/<Zeitpunkt>/`. Unveränderte Dateien werden als Hardlink auf den vorigen Stand angelegt, jeder weitere Stand belegt also nur so viel Platz wie die Änderungen. Mit „auch auf die Speicherorte kopieren“ landen die Stände zusätzlich auf den Backup-Zielen (Unterordner `websites/<name>/`) mit eigener Aufbewahrung.

Schutz vor einem „leeren“ Stand: Findet die Sicherung weniger als die Hälfte der Dateien des letzten Stands, wird sie verworfen und als Fehler gemeldet – etwa bei falschem Pfad, gesperrtem Zugang oder einer gelöschten Website. Die bisherigen Stände bleiben unberührt.

**Wiederherstellen** unter *Websites → Stand ansehen*:

- Im Stand durch die Verzeichnisse blättern, einzelne Dateien herunterladen oder Verzeichnisse als ZIP.
- „wiederherstellen“ bei einer Datei/einem Verzeichnis oder leeres Feld für die gesamte Website.
- **zurückkopieren**: fehlende und abweichende Dateien werden auf den Server geschrieben, nichts wird gelöscht.
- **exakt spiegeln**: zusätzlich werden Dateien gelöscht, die es im Stand nicht gab (z. B. nach einem Hack eingeschleuste Dateien). Pfade unter „Nicht sichern“ bleiben dabei unangetastet.
- **nur Vorschau** ist voreingestellt und zeigt im Protokoll, was kopiert bzw. gelöscht würde. Für die echte Wiederherstellung Haken entfernen und mit `WIEDERHERSTELLEN` bestätigen.
- „Auf Website“ erlaubt das Zurückspielen in eine andere konfigurierte Website, z. B. beim Umzug zu einem neuen Provider.

![Website-Stand durchsuchen und wiederherstellen](docs/screenshots/website-wiederherstellen.png)

Tipp: vor einer Wiederherstellung „Jetzt sichern“ – dann lässt sich auch die Wiederherstellung rückgängig machen.

Grenzen: Gesichert werden die **Dateien** im Webspace. Eine Datenbank der Website (z. B. MySQL bei WordPress) ist per FTP nicht erreichbar – dafür die Datensicherung des Providers nutzen oder einen regelmäßigen Datenbank-Export in den Webspace legen lassen, dann wird er mitgesichert. Inhalte eines Homepage-Baukastens, die nicht als Dateien im Webspace liegen, sind ebenfalls nicht erfasst. FTP ohne Verschlüsselung überträgt das Passwort im Klartext – wenn der Provider es anbietet, `ftps` oder `sftp` verwenden. Benötigt wird rclone ab 1.63 (im Image enthalten); bei älteren Versionen wird jeder Stand vollständig neu geladen statt per Hardlink.

## Mehrere Mandanten (Produktiv-Instanzen)

Unter **Konfiguration › eegabrechnung-Instanzen** lassen sich beliebig viele Instanzen anlegen:

- **Produktiv-Instanz** – eine eegabrechnung einer Organisation/eines Mandanten. Je Instanz einstellbar: *sichern*, *prüfen* und ein *Standby-Ziel*.
- **Standby-Instanz** – Reserve-Installation, in die eine oder mehrere Produktiv-Instanzen übertragen werden.

Jede Instanz hat einen Kurznamen (z. B. `wienergy`), der den Passwort-Eintrag in der `.env` bestimmt (`WIENERGY_API_PASSWORD`). Backups legen je Instanz einen eigenen Unterordner an, Prüfungen und Mitgliederliste zeigen die Instanz bei jedem Eintrag, und die Übersichtszeichnung stellt alle Instanzen mit ihren Verbindungen dar. Ältere Konfigurationen mit einer Quelle werden automatisch übernommen.

## Weitere Container mitsichern

Bei jeder Produktiv-Instanz sucht **„Container auf diesem Rechner suchen“** alle übrigen Container auf demselben Rechner (ohne eegabrechnung selbst und ohne diese Appliance) und zeigt sie mit Image, Compose-Projekt, Status und Anzahl der Mounts. Per Haken ausgewählte Container werden beim Backup mitgesichert:

- ihre Docker-Volumes und beschreibbaren Verzeichnis-Mounts,
- die Compose-Konfiguration ihres Projekts (Compose-Dateien, `.env`, `*.toml`, `*.yaml`, `config/` …),
- die Container-Einstellungen (`docker inspect`),
- bei Postgres-, MySQL- und MariaDB-Containern ein Datenbank-Dump statt einer Kopie des laufenden Datenverzeichnisses.

Die Prüfungen melden außerdem, wenn ein ausgewählter Container nicht läuft.

![Produktiv-Instanz mit Standby-Ziel und Auswahl weiterer Container](docs/screenshots/instanz-container.png)

## Mitglieder & Zählpunkte

Die Seite **Mitglieder** listet je Instanz und Gemeinschaft alle Mitglieder und Zählpunkte, die nicht (mehr) aktiv sind – mit Grund aus eegabrechnung und den Antwortcodes der Netzbetreiber:

| Kategorie | Bedeutung |
|---|---|
| Datenfreigabe ausständig | Netzbetreiber hat die Anmeldung vorgemerkt, das Mitglied muss im Netzbetreiber-Portal zustimmen (Link, wenn bekannt) |
| Datenfreigabe abgelehnt | Mitglied hat abgelehnt, nicht reagiert oder die Zustimmung entzogen |
| vom Netzbetreiber abgelehnt | z. B. nicht teilnahmeberechtigt, bereits zugeordnet, nicht im Bereich der Gemeinschaft |
| kein Smart Meter | Netzbetreiber muss erst einen fernauslesbaren Zähler einbauen |
| nicht angemeldet | Zählpunkt ohne Anmeldung beim Netzbetreiber |
| Anmeldung läuft / aktiv ab Stichtag | Antwort ausständig bzw. Teilnahme beginnt später |
| abgemeldet, Mitglied inaktiv, ohne aktiven Zählpunkt | Austritte und Lücken in den Stammdaten |

Filter nach Gemeinschaft, Kategorie und Wichtigkeit; Export als CSV. Die Auswertung läuft mit jeder Prüfung.

![Mitglieder und Zählpunkte mit Grund](docs/screenshots/mitglieder.png)

## Prüfungen & Routineaufgaben

Unter **Prüfungen** (Zeitplan in der Konfiguration, Standard täglich 06:30) kontrolliert die Appliance die eegabrechnung-Instanz über deren API und per SSH:

| Prüfung | Hinweis, wenn … |
|---|---|
| eegabrechnung erreichbar | Anmeldung scheitert |
| EDA-Worker | letzter Abruf älter als 3 h oder Fehler gemeldet |
| EDA-Fehler / EDA-Prozesse | Nachrichten im Fehlerspeicher, Prozesse abgelehnt/fehlerhaft oder über der Frist |
| Messdaten aktuell | letzte Messwerte älter als 3 Tage |
| Messdaten vollständig | Zählpunkte mit Lücken in den letzten 60 Tagen |
| Abrechnung der Vorperiode | je nach Abrechnungszeitraum der Gemeinschaft (Monat, Quartal, …): *erledigt*, *möglich* (Daten vollständig, noch kein Lauf) oder *noch nicht möglich* (Lücken) |
| Container, Speicherplatz | ein Container läuft nicht, Platte über 85 % |
| Backup, Replikation, Standby | letzter Lauf fehlgeschlagen oder zu alt, Standby nicht erreichbar |

![Prüfungen mit Ergebnissen je Energiegemeinschaft und Routineaufgaben](docs/screenshots/pruefungen.png)

Routineaufgaben – jede einzeln automatisch oder nur per Knopf:

- **EDA-Postfach abrufen** (Standard: automatisch vor jeder Prüfung).
- **Fehlende Messdaten anfordern**: sendet für Lücken der letzten 60 Tage, die älter als 3 Tage sind, Anforderungen (CR_REQ_PT) an den Netzbetreiber – in 7-Tage-Abschnitten, höchstens 20 je Lauf, jeden Zählpunkt höchstens einmal in 7 Tagen und nicht, wenn schon eine Anforderung läuft. Standard: nur manuell.
- **Abrechnungsentwurf der Vorperiode**: legt in eegabrechnung einen Abrechnungslauf als *Entwurf* an, wenn die Daten vollständig sind und noch keiner existiert. Finalisieren und Versand bleiben in eegabrechnung. Bei Gemeinschaften mit eingeschalteter Auto-Abrechnung von eegabrechnung wird automatisch nichts angelegt. Standard: nur manuell.

Hinweise und Fehler gehen wie bei den Backups per E-Mail/Webhook/Healthcheck hinaus.

## Name und Logo

Unter **Konfiguration › Allgemein** lassen sich der Name oben links und das Logo daneben ändern (Bild hochladen, wird automatisch zugeschnitten; „Standard wiederherstellen“ setzt das WiEnergy-Logo zurück). Fußzeile, Copyright- und Lizenzhinweise sind fest vorgegeben.

## Weboberfläche

Die Menüpunkte folgen den Blöcken der Übersicht: **Übersicht · Backup · Replikation · Website-Backup · Prüfungen · Verbindungen · Konfiguration**. Jeder Block der Übersicht führt mit einem Klick auf die Überschrift zur passenden Seite. Unter den Blöcken steht die automatisch erzeugte Zeichnung der Verbindungen. Bei jeder eegabrechnung-Instanz mit Host-Zugriff listet sie die Container dieser Instanz mit Zustand (grün = läuft, rot = gestoppt/fehlt) sowie die zusätzlich gesicherten Container (Kennzeichen „+ Backup“); weitere, nicht gesicherte Container werden nur gezählt. Die Liste wird bei jeder Prüfung und bei „Container auf diesem Rechner suchen“ aktualisiert.

## Kommandozeile

```bash
docker compose exec eegabrechnung-backup python -m app backup
docker compose exec eegabrechnung-backup python -m app replicate
docker compose exec eegabrechnung-backup python -m app website
docker compose exec eegabrechnung-backup python -m app checks
docker compose exec eegabrechnung-backup python -m app check-config
```

## Entwicklung / Tests

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

Die Tests laufen gegen einen Nachbau der eegabrechnung-API (`tests/mock_eeg.py`, Verhalten wie `api/internal/handler/backup.go`) und Platzhalter für `docker`/`rclone`; der FTP-Server wird durch ein Verzeichnis nachgebildet.

## Lizenz

Copyright (C) 2026 EEG WiEnergy (office@eeg-wienergy.at) und Mitwirkende

Das WiEnergy-Logo (`app/static/brand/`) ist Eigentum der EEG WiEnergy und nicht Teil der AGPL-Lizenz; wer die Software für eine andere Gemeinschaft nutzt, ersetzt es durch ein eigenes Logo.

Dieses Programm ist freie Software: Sie können es unter den Bedingungen der
[GNU Affero General Public License Version 3](LICENSE) weitergeben und/oder verändern.
Es wird OHNE JEDE GEWÄHRLEISTUNG bereitgestellt.
