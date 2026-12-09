from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager
import hmac
import json
import os

from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text

CURRENCIES = ["USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD"]
PILLARS = {"fundamentals": .30, "central": .25, "yields": .20, "inflation": .15, "risk": .10}
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
if not DATABASE_URL:
    DATABASE_URL = "sqlite:///" + str(Path(__file__).with_name("marco_iq.sqlite3"))
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {"sslmode": "require"},
)

app = FastAPI(title="Marco IQ Engine", version="1.1.0")
origins = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "*").split(",") if x.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["Content-Type", "X-Admin-Key"])

@contextmanager
def db():
    with engine.begin() as conn:
        yield conn

def init():
    with db() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS scores (
            currency TEXT PRIMARY KEY, pillars TEXT NOT NULL, previous_score FLOAT NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, explanation TEXT NOT NULL DEFAULT '')"""))
        if engine.dialect.name == "postgresql":
            conn.execute(text("""CREATE TABLE IF NOT EXISTS evidence (
                id BIGSERIAL PRIMARY KEY, currency TEXT NOT NULL, title TEXT NOT NULL,
                event_date TEXT, pillar TEXT NOT NULL, impact FLOAT NOT NULL, details TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"""))
        else:
            conn.execute(text("""CREATE TABLE IF NOT EXISTS evidence (
                id INTEGER PRIMARY KEY AUTOINCREMENT, currency TEXT NOT NULL, title TEXT NOT NULL,
                event_date TEXT, pillar TEXT NOT NULL, impact FLOAT NOT NULL, details TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"""))
        now = datetime.now(timezone.utc).isoformat()
        for cur in CURRENCIES:
            conn.execute(text("INSERT INTO scores(currency,pillars,updated_at) VALUES(:currency,:pillars,:updated_at) ON CONFLICT(currency) DO NOTHING"),
                         {"currency": cur, "pillars": json.dumps({k: 0 for k in PILLARS}), "updated_at": now})

init()

def require_admin(x_admin_key: str | None = Header(default=None)):
    expected = os.getenv("MARCO_ADMIN_KEY", "")
    if not expected:
        raise HTTPException(status_code=503, detail="Backend write access is not configured")
    if not x_admin_key or not hmac.compare_digest(x_admin_key, expected):
        raise HTTPException(status_code=401, detail="Admin key missing or incorrect")

def weighted(p):
    return round(sum(max(-5, min(5, float(p.get(k, 0)))) * w for k, w in PILLARS.items()), 3)

def stance(s):
    if s >= 3: return "strong bullish"
    if s >= 1: return "bullish"
    if s <= -3: return "strong bearish"
    if s <= -1: return "bearish"
    return "neutral"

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
    return {"status": "ok", "service": "Marco IQ Engine", "database": engine.dialect.name, "live_data_connected": False}

@app.get("/scores")
def get_scores():
    with db() as conn:
        rows = conn.execute(text("SELECT * FROM scores ORDER BY currency")).mappings().all()
    out = []
    for r in rows:
        p = json.loads(r["pillars"])
        out.append({"currency": r["currency"], "pillars": p, "score": weighted(p),
                    "previous_score": r["previous_score"], "stance": stance(weighted(p)),
                    "updated_at": r["updated_at"], "explanation": r["explanation"]})
    return {"scores": out, "weights": PILLARS, "data_status": "manual inputs; no live feed connected"}

@app.put("/scores/{currency}", dependencies=[Depends(require_admin)])
def put_score(currency: str, body: ScoreInput):
    currency = currency.upper()
    if currency not in CURRENCIES: raise HTTPException(404, "Unknown currency")
    if set(body.pillars) - set(PILLARS): raise HTTPException(400, "Unknown scoring pillar")
    p = {k: max(-5, min(5, float(body.pillars.get(k, 0)))) for k in PILLARS}
    with db() as conn:
        old = conn.execute(text("SELECT pillars FROM scores WHERE currency=:currency"), {"currency": currency}).mappings().first()
        prev = weighted(json.loads(old["pillars"])) if old else 0
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(text("""INSERT INTO scores(currency,pillars,previous_score,updated_at,explanation)
            VALUES(:currency,:pillars,:previous_score,:updated_at,:explanation)
            ON CONFLICT(currency) DO UPDATE SET previous_score=:previous_score,pillars=:pillars,
            updated_at=:updated_at,explanation=:explanation"""),
            {"currency": currency, "pillars": json.dumps(p), "previous_score": prev,
             "updated_at": now, "explanation": body.explanation})
    return {"currency": currency, "previous_score": prev, "score": weighted(p), "stance": stance(weighted(p))}

@app.post("/evidence", status_code=201, dependencies=[Depends(require_admin)])
def add_evidence(body: EvidenceInput):
    cur = body.currency.upper()
    if cur not in CURRENCIES: raise HTTPException(400, "Unsupported currency")
    if body.pillar not in PILLARS: raise HTTPException(400, "Unsupported pillar")
    with db() as conn:
        result = conn.execute(text("""INSERT INTO evidence(currency,title,event_date,pillar,impact,details,source_url,created_at)
            VALUES(:currency,:title,:event_date,:pillar,:impact,:details,:source_url,:created_at) RETURNING id"""),
            {"currency": cur, "title": body.title, "event_date": body.event_date, "pillar": body.pillar,
             "impact": body.impact, "details": body.details, "source_url": body.source_url,
             "created_at": datetime.now(timezone.utc).isoformat()})
        eid = result.scalar_one()
    return {"id": eid, "saved": True}

@app.get("/evidence")
def list_evidence(currency: str | None = None):
    with db() as conn:
        if currency:
            rows = conn.execute(text("SELECT * FROM evidence WHERE currency=:currency ORDER BY id DESC"),
                                {"currency": currency.upper()}).mappings().all()
        else:
            rows = conn.execute(text("SELECT * FROM evidence ORDER BY id DESC")).mappings().all()
    return {"evidence": [dict(r) for r in rows]}

@app.get("/pairs")
def pairs():
    with db() as conn:
        rows = conn.execute(text("SELECT currency,pillars FROM scores")).mappings().all()
    vals = {r["currency"]: weighted(json.loads(r["pillars"])) for r in rows}
    result = []
    for base in CURRENCIES:
        for quote in CURRENCIES:
            if base != quote:
                s = round(vals[base] - vals[quote], 3)
                result.append({"pair": base + quote, "base_score": vals[base], "quote_score": vals[quote],
                               "relative_score": s, "outlook": stance(s)})
    return {"pairs": result}
