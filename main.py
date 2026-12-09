from datetime import datetime, timezone
from pathlib import Path
import json, sqlite3
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

DB = Path(__file__).with_name("marco_iq.sqlite3")
CURRENCIES = ["USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD"]
PILLARS = {"fundamentals": .30, "central": .25, "yields": .20, "inflation": .15, "risk": .10}
app = FastAPI(title="Marco IQ Engine", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

def connect():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def init():
    with connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS scores (
            currency TEXT PRIMARY KEY, pillars TEXT NOT NULL, previous_score REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, explanation TEXT NOT NULL DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT, currency TEXT NOT NULL, title TEXT NOT NULL,
            event_date TEXT, pillar TEXT NOT NULL, impact REAL NOT NULL, details TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)""")
        for cur in CURRENCIES:
            c.execute("INSERT OR IGNORE INTO scores(currency,pillars,updated_at) VALUES(?,?,?)",
                      (cur, json.dumps({k: 0 for k in PILLARS}), datetime.now(timezone.utc).isoformat()))
init()

def weighted(p):
    return round(sum(max(-5,min(5,float(p.get(k,0))))*w for k,w in PILLARS.items()), 3)

class ScoreInput(BaseModel):
    pillars: dict[str, float] = Field(default_factory=dict)
    explanation: str = ""

class EvidenceInput(BaseModel):
    currency: str
    title: str
    event_date: str | None = None
    pillar: str
    impact: float = Field(ge=-5, le=5)
    details: str = ""
    source_url: str = ""

@app.get("/health")
def health():
    return {"status":"ok","service":"Marco IQ Engine","live_data_connected":False}

@app.get("/scores")
def get_scores():
    with connect() as c:
        rows = c.execute("SELECT * FROM scores ORDER BY currency").fetchall()
    out=[]
    for r in rows:
        p=json.loads(r["pillars"])
        out.append({"currency":r["currency"],"pillars":p,"score":weighted(p),
                    "previous_score":r["previous_score"],"stance":stance(weighted(p)),
                    "updated_at":r["updated_at"],"explanation":r["explanation"]})
    return {"scores":out,"weights":PILLARS,"data_status":"manual inputs; no live feed connected"}

def stance(s):
    if s >= 3: return "strong bullish"
    if s >= 1: return "bullish"
    if s <= -3: return "strong bearish"
    if s <= -1: return "bearish"
    return "neutral"

@app.put("/scores/{currency}")
def put_score(currency: str, body: ScoreInput):
    currency=currency.upper()
    if currency not in CURRENCIES: raise HTTPException(404,"Unknown currency")
    if set(body.pillars)-set(PILLARS): raise HTTPException(400,"Unknown scoring pillar")
    p={k:max(-5,min(5,float(body.pillars.get(k,0)))) for k in PILLARS}
    with connect() as c:
        old=c.execute("SELECT pillars FROM scores WHERE currency=?",(currency,)).fetchone()
        prev=weighted(json.loads(old["pillars"])) if old else 0
        c.execute("""INSERT INTO scores(currency,pillars,previous_score,updated_at,explanation)
          VALUES(?,?,?,?,?) ON CONFLICT(currency) DO UPDATE SET
          previous_score=excluded.previous_score,pillars=excluded.pillars,
          updated_at=excluded.updated_at,explanation=excluded.explanation""",
          (currency,json.dumps(p),prev,datetime.now(timezone.utc).isoformat(),body.explanation))
    return {"currency":currency,"previous_score":prev,"score":weighted(p),"stance":stance(weighted(p))}

@app.post("/evidence",status_code=201)
def add_evidence(body: EvidenceInput):
    cur=body.currency.upper()
    if cur not in CURRENCIES: raise HTTPException(400,"Unsupported currency")
    if body.pillar not in PILLARS: raise HTTPException(400,"Unsupported pillar")
    with connect() as c:
        cur=c.execute("""INSERT INTO evidence(currency,title,event_date,pillar,impact,details,source_url,created_at)
          VALUES(?,?,?,?,?,?,?,?)""",(cur,body.title,body.event_date,body.pillar,body.impact,
          body.details,body.source_url,datetime.now(timezone.utc).isoformat()))
        eid=cur.lastrowid
    return {"id":eid,"saved":True}

@app.get("/evidence")
def list_evidence(currency: str | None = None):
    with connect() as c:
        if currency:
            rows=c.execute("SELECT * FROM evidence WHERE currency=? ORDER BY id DESC",(currency.upper(),)).fetchall()
        else:
            rows=c.execute("SELECT * FROM evidence ORDER BY id DESC").fetchall()
    return {"evidence":[dict(r) for r in rows]}

@app.get("/pairs")
def pairs():
    with connect() as c:
        rows=c.execute("SELECT currency,pillars FROM scores").fetchall()
    vals={r["currency"]:weighted(json.loads(r["pillars"])) for r in rows}
    result=[]
    for base in CURRENCIES:
        for quote in CURRENCIES:
            if base != quote:
                s=round(vals[base]-vals[quote],3)
                result.append({"pair":base+quote,"base_score":vals[base],"quote_score":vals[quote],
                               "relative_score":s,"outlook":stance(s)})
    return {"pairs":result}
