# Tanita BC-601

Dashboard für Messwerte der Tanita BC-601. Die `DATA*.CSV`-Dateien von der SD-Karte werden per Weboberfläche hochgeladen, in SQLite gespeichert, auf Ausreißer geprüft und als Verlauf dargestellt.

## Aufbau

| Datei | Zweck |
|---|---|
| `app.py` | FastAPI-Backend: Import, Ausreißerprüfung, API, Auslieferung des Frontends |
| `index.html` | Weboberfläche (ECharts-Diagramme, Prüfliste, Personenverwaltung) |
| `Dockerfile` | Python-3.12-Image, lädt ECharts beim Build |
| `docker-compose.yml` | Unraid-Compose, Port `8087:8000`, Volume `/data` |

## Deployment auf Unraid

Das Image wird direkt aus diesem Repository gebaut (`build.context` zeigt auf die GitHub-URL). Im Stack-Verzeichnis:

```bash
docker compose up -d --build
```

Danach ist das Dashboard unter `http://<unraid-ip>:8087` erreichbar. Die Datenbank liegt unter `/mnt/user/appdata/tanita/data/tanita.db`.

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
| `GET` | `/` | Weboberfläche |
