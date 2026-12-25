import json, os, re, sqlite3, threading
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from statistics import median

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB = os.environ.get("TANITA_DB", "/data/tanita.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
GARMIN_TOKENS = os.environ.get("GARMINTOKENS", "/garmin-tokens")
GARMIN_SLOT = int(os.environ.get("GARMIN_SLOT", "1"))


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


# ---------------------------------------------------------------- Garmin Connect
# Benutzt die Tokens vom garmin-renamer (Verzeichnis GARMINTOKENS, enthält garmin_tokens.json).
_garmin = {"client": None, "status": "logged_out", "message": "", "user": ""}
_garmin_lock = threading.RLock()


def garmin_connect(force=False):
    """Mit den gespeicherten Tokens anmelden; einmal angemeldet wird der Client wiederverwendet."""
    with _garmin_lock:
        if _garmin["client"] is not None and not force:
            return _garmin["client"]
        try:
            from garminconnect import Garmin
        except ImportError as e:
            _garmin.update(status="error", message=f"garminconnect nicht installiert: {e}")
            raise HTTPException(503, _garmin["message"]) from e
        if not os.path.exists(os.path.join(GARMIN_TOKENS, "garmin_tokens.json")):
            _garmin.update(status="logged_out", message=f"Keine Garmin-Tokens in {GARMIN_TOKENS}")
            raise HTTPException(400, _garmin["message"])
        try:
            g = Garmin()
            g.login(GARMIN_TOKENS)
        except Exception as e:
            _garmin.update(status="error", message=f"Garmin-Anmeldung fehlgeschlagen: {e}")
            raise HTTPException(502, _garmin["message"]) from e
        user = next((str(v) for v in (getattr(g, "full_name", None), getattr(g, "display_name", None)) if v), "")
        _garmin.update(client=g, status="ok", message="", user=user)
        return g


def garmin_state():
    message = _garmin["message"] or ("" if _garmin["status"] == "ok" else "Noch nicht mit Garmin verbunden.")
    return {"status": _garmin["status"], "message": message, "user": _garmin["user"], "slot": GARMIN_SLOT}


def _quiet(fn, *args):
    try:
        fn(*args)
    except HTTPException:
        pass  # Status/Message hat die Funktion selbst gesetzt
    except Exception as e:  # noqa: BLE001
        _garmin.update(status="error", message=str(e))


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=_quiet, args=(garmin_connect,), daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)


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
    _quiet(garmin_connect, True)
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
    g = garmin_connect()
    try:
        resp = g.add_body_composition(timestamp=row["ts"], **body_composition(row))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Garmin-Upload fehlgeschlagen: {e}") from e
    problems = garmin_import_problems(resp)
    if problems:
        raise HTTPException(502, "Garmin hat die Messung abgelehnt: " + "; ".join(problems))
    if garmin_has_weigh_in(g, row["ts"], row["weight"]) is False:
        raise HTTPException(502, f"Garmin meldet Erfolg, führt die Messung vom {row['ts'][:16]} aber nicht – "
                                "bitte in Garmin Connect mit passendem Zeitraum prüfen.")
    stamp = datetime.now().isoformat(sep=" ", timespec="seconds")
    with db() as c:
        c.execute("UPDATE m SET garmin=? WHERE id=?", (stamp, mid))
    return {"ok": True, "garmin": stamp}


def garmin_import_problems(resp):
    """Fehlermeldungen aus Garmins FIT-Import-Antwort holen (leere Liste = angenommen)."""
    imp = resp.get("detailedImportResult") if isinstance(resp, dict) else None
    msgs = []
    for f in (imp or {}).get("failures") or []:
        found = []
        for m in (f.get("messages") or []) if isinstance(f, dict) else []:
            if isinstance(m, dict) and m.get("content"):
                found.append(str(m["content"]))
        msgs.extend(found or [str(f)[:200]])
    return msgs


def garmin_has_weigh_in(g, ts, weight):
    """Steht die Messung bei Garmin? True/False, None wenn die Abfrage nicht möglich ist.

    Garmin ordnet Wiegungen mit Körperdaten nach UTC ein, daher auch den Vortag und Folgetag abfragen.
    """
    base = datetime.fromisoformat(ts).date()
    start, end = (base - timedelta(days=1)).isoformat(), (base + timedelta(days=1)).isoformat()
    try:
        data = g.get_body_composition(start, end)
    except Exception:  # noqa: BLE001
        return None
    for e in (data or {}).get("dateWeightList") or []:
        grams = e.get("weight")
        if isinstance(grams, (int, float)) and abs(grams / 1000 - weight) <= 0.11:
            return True
    return False


@app.get("/api/garmin/weights")
def garmin_weights(start: str, end: str):
    """Diagnose: welche Wiege-Einträge Garmin im Zeitraum führt (Datum als YYYY-MM-DD)."""
    for v in (start, end):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise HTTPException(400, "Datum als YYYY-MM-DD angeben.")
    g = garmin_connect()
    try:
        data = g.get_body_composition(start, end)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Garmin-Abfrage fehlgeschlagen: {e}") from e
    entries = []
    for e in (data or {}).get("dateWeightList") or []:
        entries.append({
            "tag": e.get("calendarDate"),
            "kg": round((e.get("weight") or 0) / 1000, 2),
            "koerperfett": e.get("bodyFat"),
            "bmi": e.get("bmi"),
            "quelle": e.get("sourceType"),
        })
    return {"von": start, "bis": end, "anzahl": len(entries), "eintraege": entries}


@app.get("/")
def index():
    return FileResponse("index.html")


@app.get("/echarts.min.js")
def echarts():
    return FileResponse("echarts.min.js")
