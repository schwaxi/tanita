import json, os, re, sqlite3
from contextlib import contextmanager
from datetime import datetime
from statistics import median

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB = os.environ.get("TANITA_DB", "/data/tanita.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
app = FastAPI()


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


@app.get("/")
def index():
    return FileResponse("index.html")


@app.get("/echarts.min.js")
def echarts():
    return FileResponse("echarts.min.js")
