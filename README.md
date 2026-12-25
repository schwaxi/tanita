# Tanita BC-601

Dashboard für Messwerte der Tanita BC-601. Die `DATA*.CSV`-Dateien von der SD-Karte werden per Weboberfläche hochgeladen, in SQLite gespeichert, auf Ausreißer geprüft, als Verlauf dargestellt und bestätigte Messungen zu Garmin Connect hochgeladen.

## Screenshots

Die Screenshots sind mit Demo-Daten (Alex, Mara) aufgenommen.

| Übersicht | Verlauf (Muskeln je Segment) |
|---|---|
| ![Übersicht](docs/screenshots/dashboard.png) | ![Verlauf mit Segment-Muskeln](docs/screenshots/verlauf-segmente.png) |
| **Prüfliste und Letzte Messungen** | **Einstellungen** |
| ![Prüfliste und Messliste](docs/screenshots/pruefliste-messungen.png) | ![Einstellungen](docs/screenshots/einstellungen.png) |

## Aufbau

| Datei | Zweck |
|---|---|
| `app.py` | FastAPI-Backend: Import, Ausreißerprüfung, Garmin-Upload, API, Auslieferung des Frontends |
| `index.html` | Weboberfläche (ECharts-Diagramme, Prüfliste, Personenverwaltung) |
| `Dockerfile` | Python-3.12-Image, lädt ECharts beim Build |
| `docker-compose.yml` | Unraid-Compose, Port `8087:8000`, Volume `/data`, Unraid-Labels für WebUI-Knopf und Icon |
| `icon.png` | Container-Icon für die Unraid-Docker-Seite (PNG, weil Unraid SVG bei Container-Icons nicht anzeigt) |
| `icon.svg` | Quelldatei des Icons |

## Oberfläche

Die Gestaltung ist an [openScale](https://github.com/oliexdev/openScale) angelehnt (dunkles Material-Design):

- **Personen-Tabs** oben wechseln zwischen den Speicherplätzen.
- **Aktuell**: letzte bestätigte Messung groß mit Gewicht und Änderung zur vorherigen Messung, darunter Kacheln für BMI, Körperfett, Wasser, Muskel-/Knochenmasse, Viszeralfett und Stoffwechselalter mit Delta-Pfeilen. Rechts oben blättert man mit ‹ › oder über die Auswahlliste durch alle bestätigten Messungen der Person („n von m“); die Deltas beziehen sich dann jeweils auf die vorherige Messung.
- **Verlauf**: farbige Metrik-Kreise mit Beschriftung schalten das Diagramm um (Gewicht, BMI, Körperfett, Wasser, Muskelmasse, Knochenmasse, Viszeralfett, Stoffwechselalter sowie Fett/Muskeln je Segment); bei den Segment-Metriken erscheinen darunter Schalter für Arm re./li., Bein re./li. und Rumpf, um einzelne Linien ein- oder auszublenden. Zoomen und Ziehen direkt im Chart.
- **Prüfliste**: erscheint nur, wenn Ausreißer zu prüfen sind (Bestätigen, Verwerfen, anderer Person zuordnen).
- **Letzte Messungen**: Tabelle mit Status-Pills (bestätigt / zu prüfen / verworfen) und Garmin-Upload-Button.
- **Einstellungen**: CSV-Import und Personenverwaltung (Name, Abweichungsgrenze).

## Deployment auf Unraid

Das Image wird direkt aus diesem Repository gebaut (`build.context` zeigt auf die GitHub-URL). Voraussetzung für den Garmin-Upload: der [Garmin Gateway](https://github.com/schwaxi/garmin-gateway) läuft und beide Container hängen im gemeinsamen Docker-Netz `garmin-net` (einmalig `docker network create garmin-net`). Im Stack-Verzeichnis eine `.env` mit dem Gateway-Token anlegen:

```dotenv
GARMIN_GATEWAY_TOKEN=dasselbe-token-wie-im-gateway
GARMIN_ACCOUNT=default
```

Dann starten:

```bash
docker compose up -d --build
```

Danach ist das Dashboard unter `http://<unraid-ip>:8087` erreichbar. Die Datenbank liegt unter `/mnt/user/appdata/tanita/data/tanita.db`.

Auf der Unraid-Docker-Seite bekommt die Kachel über die Labels `net.unraid.docker.webui` und `net.unraid.docker.icon` einen **WebUI**-Knopf und das Icon `icon.png` (Unraid zeigt bei Container-Icons kein SVG an, daher PNG). Labels werden nur beim Erstellen des Containers gesetzt: nach Änderungen `docker compose up -d` ausführen (der Container wird neu erstellt), dann die Docker-Seite neu laden.

## Garmin Connect

Für den Upload und die Rückprüfung spricht Tanita mit dem [Garmin Gateway](https://github.com/schwaxi/garmin-gateway). Der Gateway hält die Garmin-Anmeldung (Tokens liegen dort, nicht mehr in Tanita) und schreibt die Körperdaten über `python-garminconnect`; Tanita selbst braucht nur die Gateway-Adresse und das Token.

| Variable | Bedeutung | Standard |
|---|---|---|
| `GARMIN_GATEWAY_URL` | Adresse des Gateways | `http://garmin-gateway:8080` |
| `GARMIN_GATEWAY_TOKEN` | Bearer-Token des Gateways (Pflicht, dasselbe wie im Gateway) | – |
| `GARMIN_ACCOUNT` | Konto im Gateway | `default` |
| `GARMIN_SLOT` | Speicherplatz der Waage, der dem Garmin-Konto gehört | `1` |

Im Dashboard zeigt die Zeile *Garmin Connect* den Anmeldestatus aus dem Gateway. In der Messliste erscheint bei bestätigten Messungen von Platz `GARMIN_SLOT` der Button **→ Garmin**; nach erfolgreichem Upload steht dort der Zeitpunkt. Ausreißer (`review`) und verworfene Messungen werden nicht hochgeladen.

Nach dem Upload prüft Tanita zurück, ob Garmin die Messung wirklich führt (Abfrage des Tages sowie Vor- und Folgetag, weil Garmin Wiegungen mit Körperdaten nach UTC einordnet). Lehnt Garmin die Datei ab oder taucht die Messung nicht auf, bleibt der Eintrag ohne Haken und die Fehlermeldung nennt den Grund. Bei älteren Uploads lässt sich der Versand über **↻** neben dem Zeitpunkt wiederholen (nur nötig, wenn die Messung in Garmin fehlt – Garmin legt sonst einen zweiten Eintrag an).

Hinweis zur Anzeige: Garmin Connect zeigt in der Gewichts-/Körperzusammensetzungs-Ansicht standardmäßig nur die letzten Tage bis Wochen. Ältere Messungen erscheinen erst, wenn der Zeitraum passend gewählt wird. Welche Einträge Garmin führt, zeigt `GET /api/garmin/weights?start=YYYY-MM-DD&end=YYYY-MM-DD`.

Feldzuordnung Tanita → Garmin (`add_body_composition`):

| Tanita | Garmin |
|---|---|
| `Wk` | `weight` |
| `FW` | `percent_fat` |
| `ww` | `percent_hydration` |
| `mr` + `ml` + `mR` + `mL` (Arme + Beine) | `muscle_mass` (Garmin: Skelettmuskelmasse) |
| `bW` | `bone_mass` |
| `IF` | `visceral_fat_rating` |
| `MI` | `bmi` |

`rA` (Stoffwechselalter) wird **nicht** übertragen: Garmin rechnet das FIT-Feld `metabolic_age` in Millisekunden um und zeigt es roh an (aus 27 Jahren wird „852037002000 Jahre“). Eine Umrechnung für den Upload hilft nicht – das FIT-Feld ist ein uint8 in Jahren (0–255), und Garmin multipliziert jeden Wert mit den Millisekunden eines Jahres.

Bei `muscle_mass` wird nicht Tanitas `mW` (gesamte Muskelmasse inkl. Rumpf/Organen, z. B. 67,1 kg) gesendet, sondern die Summe der Gliedmaßen-Segmente (`mr`+`ml`+`mR`+`mL`, z. B. 31,1 kg). Garmin zeigt dieses Feld als **Skelettmuskelmasse** an; die Garmin-Index-Waage lag für dieselbe Person bei 32,3 kg. Tanitas `mW` ist eine andere Größe und wäre in dieser Spalte irreführend.

Zum Vergleich mit Garmin: Garmin zeigt auf der Körperzusammensetzungs-Seite **Wochendurchschnitte** über alle Wiege-Einträge der Woche – stehen dort noch Einträge einer anderen Waage/App, mischen sich die Werte (`/api/garmin/weights` listet die Einträge taggenau).

Klappt die Anmeldung nicht (abgelaufene Tokens), im garmin-renamer (oder direkt im Gateway) neu einloggen und in Tanita auf **Verbinden** klicken.

## Lokale Entwicklung

```bash
python -m venv .venv
.venv/Scripts/activate        # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# Datenbank außerhalb von /data ablegen
set TANITA_DB=C:\temp\tanita.db   # Linux/macOS: export TANITA_DB=/tmp/tanita.db
uvicorn app:app --reload --port 8000
```

Mit Docker lokal (baut aus der Arbeitskopie statt von GitHub):

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

Für die Diagramme muss `echarts.min.js` neben `app.py` liegen. Im Docker-Image wird sie beim Build heruntergeladen; für lokale Tests ohne Docker einmalig:

```powershell
Invoke-WebRequest https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js -OutFile echarts.min.js
```

## API

| Methode | Pfad | Beschreibung |
|---|---|---|
| `POST` | `/api/import` | `DATA*.CSV`-Dateien hochladen (Multipart, Feld `files`) |
| `GET` | `/api/state` | Personen und Messungen |
| `PUT` | `/api/users/{slot}` | Name und Abweichungsgrenze einer Person setzen |
| `POST` | `/api/measurements/{id}` | Messung bestätigen, verwerfen oder einer Person zuordnen |
| `GET` | `/api/garmin` | Garmin-Anmeldestatus (aus dem Gateway) |
| `POST` | `/api/garmin/connect` | Anmeldestatus erneut beim Gateway abfragen |
| `POST` | `/api/measurements/{id}/garmin` | Bestätigte Messung zu Garmin Connect hochladen (`?force=1` auch erneut) |
| `GET` | `/api/garmin/weights?start=…&end=…` | Welche Wiege-Einträge Garmin im Zeitraum führt |
| `GET` | `/` | Weboberfläche |
