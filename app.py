import json, os, re, sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from statistics import median
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB = os.environ.get("TANITA_DB", "/data/tanita.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
GARMIN_SLOT = int(os.environ.get("GARMIN_SLOT", "1"))
GARMIN_GATEWAY_URL = os.environ.get("GARMIN_GATEWAY_URL", "http://garmin-gateway:8080").rstrip("/")
GARMIN_GATEWAY_TOKEN = os.environ.get("GARMIN_GATEWAY_TOKEN", "")
GARMIN_ACCOUNT = os.environ.get("GARMIN_ACCOUNT", "default").strip().lower() or "default"


@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(slot INTEGER PRIMARY KEY, name TEXT, threshold REAL DEFAULT 4);
    CREATE TABLE IF NOT EXISTS m(id INTEGER PRIMARY KEY, src INTEGER, slot INTEGER, ts TEXT,
        weight REAL, data TEXT, status TEXT, reason TEXT, suggest INTEGER,
        UNIQUE(src, ts, weight));
    """)
    if "garmin" not in {r["name"] for r in c.execute("PRAGMA table_info(m)")}:
        c.execute("ALTER TABLE m ADD COLUMN garmin TEXT")


# ---------------------------------------------------------------- Garmin Gateway
# Alle Garmin-Zugriffe laufen über den garmin-gateway: Anmeldung/Tokens dort, Upload über
# python-garminconnect, Rückprüfung und Wiege-Einträge über die Personal API bzw. python.
class GatewayError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def gateway(method, path, *, body=None, params=None, timeout=60):
    url = f"{GARMIN_GATEWAY_URL}/v1/accounts/{GARMIN_ACCOUNT}{path}"
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urlparse.urlencode(clean)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urlrequest.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if GARMIN_GATEWAY_TOKEN:
        req.add_header("Authorization", f"Bearer {GARMIN_GATEWAY_TOKEN}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urlerror.HTTPError as e:
        detail = ""
        try:
            payload = json.loads(e.read().decode("utf-8"))
            d = payload.get("detail") if isinstance(payload, dict) else None
            if isinstance(d, str):
                detail = d
            elif isinstance(d, list):
                detail = "; ".join(str(x.get("msg", x)) if isinstance(x, dict) else str(x) for x in d)
        except Exception:  # noqa: BLE001
            detail = ""
        raise GatewayError(detail or f"Gateway antwortet mit HTTP {e.code}.", e.code) from e
    except urlerror.URLError as e:
        raise GatewayError(f"Gateway nicht erreichbar ({GARMIN_GATEWAY_URL}): {e.reason}") from e
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))


def garmin_state():
    """Anmeldestatus aus dem Gateway (python-Login) inkl. Personal-API-Zustand."""
    if not GARMIN_GATEWAY_TOKEN:
        return {"status": "error", "message": "GARMIN_GATEWAY_TOKEN ist nicht gesetzt.", "user": "", "slot": GARMIN_SLOT}
    try:
        data = gateway("GET", "/status", timeout=10)
    except GatewayError as e:
        return {"status": "error", "message": str(e), "user": "", "slot": GARMIN_SLOT}
    py = (data.get("python") or {}) if isinstance(data, dict) else {}
    status = py.get("status") or "error"
    return {"status": status, "message": py.get("message") or "", "user": py.get("user") or "",
            "slot": GARMIN_SLOT, "personal": data.get("personal") if isinstance(data, dict) else None}


app = FastAPI()


def parse(text):
    for line in text.splitlines():
        t = [x.strip().strip('"') for x in line.strip().strip("{}").split(",")]
        if "MO" not in t:
            continue
        t = t[t.index("MO"):]
        d = dict(zip(t[::2], t[1::2]))
        try:
            ts = datetime.strptime(d["DT"] + " " + d["Ti"], "%d/%m/%Y %H:%M:%S")
            weight = float(d["Wk"])
        except (KeyError, ValueError):
            continue
        values = {}
        for key, val in d.items():
            try:
                values[key] = float(val)
            except ValueError:
                pass
        values.pop("CS", None)
        yield ts.isoformat(sep=" "), weight, values


def reference(c, slot, ts):
    """Median der letzten 5 bestätigten Messungen vor diesem Zeitpunkt."""
    rows = c.execute("SELECT * FROM m WHERE slot=? AND status='ok' AND ts<? ORDER BY ts DESC LIMIT 5",
                     (slot, ts)).fetchall()
    if not rows:
        return None
    data = [json.loads(r["data"]) for r in rows]
    days = (datetime.fromisoformat(ts) - datetime.fromisoformat(rows[0]["ts"])).days
    return {"w": median(r["weight"] for r in rows),
            "fat": median(d.get("FW", 0) for d in data),
            "muscle": median(d.get("mW", 0) for d in data),
            "days": days}


def compare(row, ref, threshold):
    d = json.loads(row["data"])
    dev = abs(row["weight"] - ref["w"]) / ref["w"] * 100
    # nach Pausen über 2 Wochen großzügiger, maximal +4 Prozentpunkte
    limit = threshold + min(max(ref["days"] - 14, 0) / 30 * 0.75, 4)
    muscle = abs(d.get("mW", 0) - ref["muscle"]) / max(ref["muscle"], 1) * 100
    score = (dev + abs(d.get("FW", 0) - ref["fat"]) + muscle) / 4
    return dev, limit, score


def evaluate(c):
    users = {u["slot"]: u["threshold"] for u in c.execute("SELECT * FROM users")}
    pending = c.execute("SELECT * FROM m WHERE status IN ('new','review') ORDER BY ts").fetchall()
    for row in pending:
        own = reference(c, row["slot"], row["ts"])
        status, reason, suggest = "ok", None, None
        if own:
            dev, limit, score = compare(row, own, users[row["slot"]])
            matches = []
            for slot, threshold in users.items():
                ref = reference(c, slot, row["ts"])
                if slot != row["slot"] and ref and ref["days"] <= 180:
                    o_dev, o_limit, o_score = compare(row, ref, threshold)
                    if o_dev <= o_limit:
                        matches.append((o_score, slot))
            best = min(matches, default=None)
            better = best is not None and score > 1.5 and best[0] < score / 2
            if dev > limit or better:
                status = "review"
                reason = f"{dev:.1f} % Abweichung von {own['w']:.1f} kg"
                suggest = best[1] if best and best[0] < score else None
        c.execute("UPDATE m SET status=?, reason=?, suggest=? WHERE id=?",
                  (status, reason, suggest, row["id"]))


@app.post("/api/import")
def import_files(files: list[UploadFile]):
    added = skipped = 0
    with db() as c:
        for f in files:
            match = re.fullmatch(r"DATA(\d+)\.CSV", f.filename.upper())
            if not match:
                continue
            slot = int(match[1])
            rows = list(parse(f.file.read().decode("utf-8", errors="replace")))
            if not rows:
                continue
            c.execute("INSERT OR IGNORE INTO users(slot,name) VALUES(?,?)", (slot, f"Person {slot}"))
            for ts, weight, values in rows:
                cur = c.execute("INSERT OR IGNORE INTO m(src,slot,ts,weight,data,status) VALUES(?,?,?,?,?,'new')",
                                (slot, slot, ts, weight, json.dumps(values)))
                added += cur.rowcount
                skipped += 1 - cur.rowcount
        evaluate(c)
    return {"added": added, "skipped": skipped}


@app.get("/api/state")
def state():
    with db() as c:
        users = [dict(u) for u in c.execute("SELECT * FROM users ORDER BY slot")]
        rows = [dict(r) | {"data": json.loads(r["data"])} for r in c.execute("SELECT * FROM m ORDER BY ts")]
    return {"users": users, "measurements": rows}


class User(BaseModel):
    name: str
    threshold: float


@app.put("/api/users/{slot}")
def update_user(slot: int, user: User):
    with db() as c:
        c.execute("UPDATE users SET name=?, threshold=? WHERE slot=?", (user.name, user.threshold, slot))
        evaluate(c)


class Action(BaseModel):
    status: str
    slot: int | None = None


@app.post("/api/measurements/{mid}")
def change(mid: int, a: Action):
    if a.status not in ("ok", "rejected"):
        raise HTTPException(400)
    with db() as c:
        if a.slot is not None and not c.execute("SELECT 1 FROM users WHERE slot=?", (a.slot,)).fetchone():
            raise HTTPException(400)
        c.execute("UPDATE m SET status=?, slot=COALESCE(?,slot) WHERE id=?", (a.status, a.slot, mid))
        evaluate(c)


@app.get("/api/garmin")
def garmin_info():
    return garmin_state()


@app.post("/api/garmin/connect")
def garmin_reconnect():
    return garmin_state()


def body_composition(row):
    """Tanita-Felder (siehe index.html) auf Garmin add_body_composition abbilden."""
    d = json.loads(row["data"])

    def num(key):
        v = d.get(key)
        return float(v) if isinstance(v, (int, float)) else None

    # Garmins Spalte "Skelettmuskelmasse" meint die Skelettmuskulatur (v. a. Arme und Beine).
    # Tanitas mW ist die gesamte Muskelmasse inklusive Rumpf/Organen und wäre dort zu hoch.
    # Daher die Summe der Gliedmaßen-Segmente senden (mr/ml/mR/mL), die auf dem Niveau der
    # Garmin-Index-Waage liegt (z. B. 31,1 kg statt 32,3 kg).
    limbs = [num("mr"), num("ml"), num("mR"), num("mL")]
    skeletal = round(sum(limbs), 1) if all(v is not None for v in limbs) else None

    values = {
        "weight": row["weight"],
        "percent_fat": num("FW"),
        "percent_hydration": num("ww"),
        "muscle_mass": skeletal,
        "bone_mass": num("bW"),
        "visceral_fat_rating": num("IF"),
        # metabolic_age (rA) wird bewusst nicht gesendet: Garmin rechnet das FIT-Feld in
        # Millisekunden um und zeigt es roh an (27 Jahre -> 852037002000 Jahre).
        "bmi": num("MI"),
    }
    return {k: v for k, v in values.items() if v is not None}


@app.post("/api/measurements/{mid}/garmin")
def upload_garmin(mid: int, force: bool = False):
    with db() as c:
        row = c.execute("SELECT * FROM m WHERE id=?", (mid,)).fetchone()
    if row is None:
        raise HTTPException(404, "Messung nicht gefunden.")
    if row["status"] != "ok":
        raise HTTPException(400, "Nur bestätigte Messungen werden zu Garmin hochgeladen.")
    if row["slot"] != GARMIN_SLOT:
        raise HTTPException(400, f"Garmin Connect ist Platz {GARMIN_SLOT} zugeordnet.")
    if row["garmin"] and not force:
        raise HTTPException(400, f"Schon hochgeladen ({row['garmin']}).")
    state = garmin_state()
    if state["status"] != "ok":
        raise HTTPException(502, state["message"] or "Nicht mit Garmin verbunden (Garmin Gateway).")
    payload = {"timestamp": row["ts"], **body_composition(row)}
    try:
        gateway("POST", "/weights", body=payload, timeout=120)
    except GatewayError as e:
        msg = str(e)
        if msg.startswith("Garmin"):
            raise HTTPException(502, msg) from e
        raise HTTPException(502, f"Garmin-Upload fehlgeschlagen: {msg}") from e
    if garmin_has_weigh_in(row["ts"], row["weight"]) is False:
        raise HTTPException(502, f"Garmin meldet Erfolg, führt die Messung vom {row['ts'][:16]} aber nicht – "
                                "bitte in Garmin Connect mit passendem Zeitraum prüfen.")
    stamp = datetime.now().isoformat(sep=" ", timespec="seconds")
    with db() as c:
        c.execute("UPDATE m SET garmin=? WHERE id=?", (stamp, mid))
    return {"ok": True, "garmin": stamp}


def garmin_has_weigh_in(ts, weight):
    """Steht die Messung bei Garmin? True/False, None wenn die Abfrage nicht möglich ist.

    Garmin ordnet Wiegungen mit Körperdaten nach UTC ein, daher auch den Vortag und Folgetag abfragen.
    """
    base = datetime.fromisoformat(ts).date()
    start, end = (base - timedelta(days=1)).isoformat(), (base + timedelta(days=1)).isoformat()
    try:
        rows = gateway("GET", "/weights", params={"from": start, "to": end})
    except GatewayError:
        return None
    for e in rows or []:
        kg = e.get("kg") if isinstance(e, dict) else None
        if isinstance(kg, (int, float)) and abs(kg - weight) <= 0.11:
            return True
    return False


@app.get("/api/garmin/weights")
def garmin_weights(start: str, end: str):
    """Diagnose: welche Wiege-Einträge Garmin im Zeitraum führt (Datum als YYYY-MM-DD)."""
    for v in (start, end):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise HTTPException(400, "Datum als YYYY-MM-DD angeben.")
    try:
        rows = gateway("GET", "/weights", params={"from": start, "to": end})
    except GatewayError as e:
        raise HTTPException(502, f"Garmin-Abfrage fehlgeschlagen: {e}") from e
    entries = [{"tag": e.get("date"), "kg": e.get("kg"), "koerperfett": e.get("bodyFat"),
                "bmi": e.get("bmi"), "quelle": e.get("source")}
               for e in rows or [] if isinstance(e, dict)]
    return {"von": start, "bis": end, "anzahl": len(entries), "eintraege": entries}


@app.get("/")
def index():
    return FileResponse("index.html")


@app.get("/echarts.min.js")
def echarts():
    return FileResponse("echarts.min.js")
