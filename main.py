from datetime import datetime, timezone, timedelta
from pathlib import Path
from io import BytesIO
from html import unescape
from contextlib import contextmanager
import hmac
import csv
import json
import re
import os

import httpx

from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from central_bank_feeds import build_router as build_central_bank_router
from central_bank_intelligence import build_router as build_central_bank_intelligence_router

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
# Keep the existing frontend origins working and allow the GitHub Pages site.
if "*" not in origins and "https://marco-iq.github.io" not in origins:
    origins.append("https://marco-iq.github.io")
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
        if engine.dialect.name == "postgresql":
            conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_assessments (
                id BIGSERIAL PRIMARY KEY, currency TEXT NOT NULL, bank_name TEXT NOT NULL,
                policy_rate FLOAT, decision_date TEXT, decision TEXT NOT NULL DEFAULT 'unknown',
                vote_split TEXT NOT NULL DEFAULT '', guidance TEXT NOT NULL DEFAULT 'unknown',
                balance_sheet_stance TEXT NOT NULL DEFAULT 'unknown',
                market_expectation TEXT NOT NULL DEFAULT 'unknown', score FLOAT NOT NULL,
                explanation TEXT NOT NULL, source_name TEXT NOT NULL, source_url TEXT NOT NULL,
                assessed_at TEXT NOT NULL)"""))
        else:
            conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_assessments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, currency TEXT NOT NULL, bank_name TEXT NOT NULL,
                policy_rate FLOAT, decision_date TEXT, decision TEXT NOT NULL DEFAULT 'unknown',
                vote_split TEXT NOT NULL DEFAULT '', guidance TEXT NOT NULL DEFAULT 'unknown',
                balance_sheet_stance TEXT NOT NULL DEFAULT 'unknown',
                market_expectation TEXT NOT NULL DEFAULT 'unknown', score FLOAT NOT NULL,
                explanation TEXT NOT NULL, source_name TEXT NOT NULL, source_url TEXT NOT NULL,
                assessed_at TEXT NOT NULL)"""))
        conn.execute(text("""CREATE TABLE IF NOT EXISTS macro_observations (
            currency TEXT NOT NULL, indicator TEXT NOT NULL, observation_date TEXT NOT NULL,
            value FLOAT NOT NULL, units TEXT NOT NULL DEFAULT '', frequency TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL, source_url TEXT NOT NULL DEFAULT '', fetched_at TEXT NOT NULL,
            PRIMARY KEY(currency, indicator, observation_date, source))"""))
        conn.execute(text("""CREATE TABLE IF NOT EXISTS score_snapshots (
            snapshot_date TEXT NOT NULL, currency TEXT NOT NULL, score FLOAT NOT NULL,
            stance TEXT NOT NULL, pillars TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(snapshot_date, currency))"""))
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

app.include_router(build_central_bank_router(engine, db, require_admin))
app.include_router(build_central_bank_intelligence_router(engine, db, require_admin))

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


class CentralBankAssessmentInput(BaseModel):
    bank_name: str = Field(min_length=2, max_length=100)
    policy_rate: float | None = Field(default=None, ge=-2, le=50)
    decision_date: str | None = None
    decision: str = Field(default="unknown", pattern="^(hike|hold|cut|unknown)$")
    vote_split: str = Field(default="", max_length=100)
    guidance: str = Field(default="unknown", pattern="^(hawkish|neutral|dovish|unknown)$")
    balance_sheet_stance: str = Field(default="unknown", pattern="^(tightening|neutral|easing|unknown)$")
    market_expectation: str = Field(default="unknown", pattern="^(hikes|hold|cuts|unknown)$")
    explanation: str = Field(min_length=5, max_length=3000)
    source_name: str = Field(min_length=2, max_length=150)
    source_url: str = Field(min_length=8, max_length=1000)


def central_bank_score(body):
    """Transparent directional score; no unverified policy-rate level scoring."""
    score = 0.0
    components = []
    guidance_points = {"hawkish": 2.0, "neutral": 0.0, "dovish": -2.0}
    balance_points = {"tightening": 1.0, "neutral": 0.0, "easing": -1.0}
    if body.guidance != "unknown":
        points = guidance_points[body.guidance]
        score += points
        components.append(f"guidance {body.guidance} ({points:+.1f})")
    if body.balance_sheet_stance != "unknown":
        points = balance_points[body.balance_sheet_stance]
        score += points
        components.append(f"balance sheet {body.balance_sheet_stance} ({points:+.1f})")
    surprise = {
        ("hike", "hold"): 1.0, ("hike", "cuts"): 1.0,
        ("cut", "hold"): -1.0, ("cut", "hikes"): -1.0,
        ("hold", "hikes"): -1.0, ("hold", "cuts"): 1.0,
    }
    key = (body.decision, body.market_expectation)
    if key in surprise:
        points = surprise[key]
        score += points
        components.append(f"decision versus stated expectation ({points:+.1f})")
    return round(max(-5.0, min(5.0, score)), 2), components


@app.get("/central-banks")
def get_central_banks():
    with db() as conn:
        rows = conn.execute(text("""SELECT a.* FROM central_bank_assessments a
            JOIN (SELECT currency, MAX(id) AS latest_id FROM central_bank_assessments GROUP BY currency) latest
            ON a.id=latest.latest_id ORDER BY a.currency""")).mappings().all()
    return {"assessments": [dict(r) for r in rows], "count": len(rows),
            "note": "Latest recorded assessment per currency; entries may be manually verified or narrowly auto-applied from explicit official rate-action releases."}


@app.get("/central-banks/history")
def central_bank_history(currency: str | None = None, limit: int = 50):
    limit = max(1, min(200, limit))
    with db() as conn:
        if currency:
            cur = currency.upper()
            if cur not in CURRENCIES:
                raise HTTPException(400, "Unsupported currency")
            rows = conn.execute(text("""SELECT * FROM central_bank_assessments
                WHERE currency=:currency ORDER BY id DESC LIMIT :limit"""),
                {"currency": cur, "limit": limit}).mappings().all()
        else:
            rows = conn.execute(text("SELECT * FROM central_bank_assessments ORDER BY id DESC LIMIT :limit"),
                                {"limit": limit}).mappings().all()
    return {"history": [dict(r) for r in rows], "count": len(rows)}


@app.post("/central-banks/{currency}", status_code=201, dependencies=[Depends(require_admin)])
def record_central_bank_assessment(currency: str, body: CentralBankAssessmentInput):
    cur = currency.upper()
    if cur not in CURRENCIES:
        raise HTTPException(400, "Unsupported currency")
    if body.decision_date:
        try:
            datetime.strptime(body.decision_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "decision_date must use YYYY-MM-DD")
    if not body.source_url.startswith(("https://", "http://")):
        raise HTTPException(400, "source_url must be an HTTP or HTTPS URL")
    score, components = central_bank_score(body)
    now = datetime.now(timezone.utc).isoformat()
    score_components = ", ".join(components) if components else "No directional scoring inputs supplied"
    assessment_explanation = (f"{body.bank_name}: {body.explanation} "
        f"Rule-based central-bank score {score:+.2f}/5. Components: {score_components}. "
        "Policy-rate level and vote split are recorded as context, not independently scored. "
        "Decision surprise is only approximated against the submitted expectation; no market-pricing feed is connected.")
    with db() as conn:
        conn.execute(text("""INSERT INTO central_bank_assessments
            (currency,bank_name,policy_rate,decision_date,decision,vote_split,guidance,
             balance_sheet_stance,market_expectation,score,explanation,source_name,source_url,assessed_at)
            VALUES(:currency,:bank_name,:policy_rate,:decision_date,:decision,:vote_split,:guidance,
             :balance_sheet_stance,:market_expectation,:score,:explanation,:source_name,:source_url,:assessed_at)"""),
            {"currency": cur, "bank_name": body.bank_name, "policy_rate": body.policy_rate,
             "decision_date": body.decision_date, "decision": body.decision, "vote_split": body.vote_split,
             "guidance": body.guidance, "balance_sheet_stance": body.balance_sheet_stance,
             "market_expectation": body.market_expectation, "score": score,
             "explanation": assessment_explanation, "source_name": body.source_name,
             "source_url": body.source_url, "assessed_at": now})
        old = conn.execute(text("SELECT pillars FROM scores WHERE currency=:currency"),
                           {"currency": cur}).mappings().first()
        pillars = json.loads(old["pillars"]) if old else {k: 0 for k in PILLARS}
        previous = weighted(pillars)
        pillars["central"] = score
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency=:currency"""),
            {"pillars": json.dumps(pillars), "previous": previous, "updated": now,
             "explanation": assessment_explanation, "currency": cur})
    return {"currency": cur, "bank_name": body.bank_name, "central_score": score,
            "previous_total_score": previous, "new_total_score": weighted(pillars),
            "stance": stance(weighted(pillars)), "score_components": components,
            "saved_to_history": True, "source": body.source_name, "assessed_at": now,
            "warning": "Assessment is only as current as the verified information submitted. No automatic central-bank feed is connected."}


# First supported provider: FRED. API key is configured as a server-side secret.
FRED_SERIES = {
    "CPIAUCSL": ("USD", "consumer_price_index", "Index 1982-1984=100", "Monthly"),
    "CPILFESL": ("USD", "core_cpi", "Index 1982-1984=100", "Monthly"),
    "UNRATE": ("USD", "unemployment_rate", "Percent", "Monthly"),
    "PAYEMS": ("USD", "nonfarm_payrolls", "Thousands of persons", "Monthly"),
    "AWHMAN": ("USD", "average_hourly_earnings", "USD per hour", "Monthly"),
    "GDPC1": ("USD", "real_gdp", "Billions of chained 2017 dollars", "Quarterly"),
    "RSAFS": ("USD", "retail_sales", "Millions of USD", "Monthly"),
    "INDPRO": ("USD", "industrial_production", "Index 2017=100", "Monthly"),
    "FEDFUNDS": ("USD", "federal_funds_rate", "Percent", "Monthly"),
    "DGS2": ("USD", "treasury_2y_yield", "Percent", "Daily"),
    "DFII10": ("USD", "real_10y_treasury_yield", "Percent", "Daily"),
    "DGS10": ("USD", "treasury_10y_yield", "Percent", "Daily"),
    # OECD Main Economic Indicators 10-year sovereign yields, monthly.
    # EUR uses Germany's Bund yield as a current benchmark proxy because the
    # Euro Area 19-country aggregate series is no longer current.
    "IRLTLT01USM156N": ("USD", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01DEM156N": ("EUR", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01GBM156N": ("GBP", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01CAM156N": ("CAD", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01CHM156N": ("CHF", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01AUM156N": ("AUD", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01JPM156N": ("JPY", "government_bond_yield_10y", "Percent", "Monthly"),
    "IRLTLT01NZM156N": ("NZD", "government_bond_yield_10y", "Percent", "Monthly"),
    "VIXCLS": ("USD", "vix", "Index", "Daily"),
    "SP500": ("USD", "sp500_index", "Index", "Daily"),
    "NFCI": ("USD", "national_financial_conditions_index", "Index", "Weekly"),
    "DCOILWTICO": ("USD", "wti_crude_oil", "USD per barrel", "Daily"),
}

@app.get("/data/catalog")
def data_catalog():
    return {"provider": "Federal Reserve Economic Data (FRED)",
            "configured": bool(os.getenv("FRED_API_KEY")),
            "series": [{"series_id": k, "currency": v[0], "indicator": v[1],
                        "units": v[2], "frequency": v[3]} for k, v in FRED_SERIES.items()]}

@app.get("/data/observations")
def get_observations(currency: str | None = None, indicator: str | None = None, limit: int = 250):
    limit = max(1, min(1000, limit))
    clauses, params = [], {"limit": limit}
    if currency:
        clauses.append("currency=:currency")
        params["currency"] = currency.upper()
    if indicator:
        clauses.append("indicator=:indicator")
        params["indicator"] = indicator
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with db() as conn:
        rows = conn.execute(text("SELECT * FROM macro_observations" + where +
                                 " ORDER BY observation_date DESC LIMIT :limit"), params).mappings().all()
    return {"observations": [dict(r) for r in rows], "count": len(rows)}

@app.post("/data/ingest/fred", dependencies=[Depends(require_admin)])
def ingest_fred(series_ids: list[str] | None = None, start_date: str | None = None):
    api_key = os.getenv("FRED_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(503, "FRED_API_KEY is not configured on the backend")
    requested = list(dict.fromkeys(series_ids or list(FRED_SERIES)))
    unknown = [sid for sid in requested if sid not in FRED_SERIES]
    if unknown:
        raise HTTPException(400, "Unsupported FRED series: " + ", ".join(unknown))
    if start_date is not None and (len(start_date) != 10 or start_date[4:5] != "-" or start_date[7:8] != "-"):
        raise HTTPException(400, "start_date must use YYYY-MM-DD")
    saved = 0
    series_results = []
    fetched_at = datetime.now(timezone.utc).isoformat()
    try:
        with httpx.Client(timeout=httpx.Timeout(20.0, connect=8.0), limits=httpx.Limits(max_connections=4)) as client:
            for sid in requested:
                currency, indicator, units, frequency = FRED_SERIES[sid]
                # Incremental refresh: overlap the latest stored point by 90 days
                # so recent revisions are picked up without re-downloading a decade.
                if start_date:
                    series_start = start_date
                else:
                    with db() as conn:
                        latest = conn.execute(text("""SELECT MAX(observation_date)
                            FROM macro_observations
                            WHERE currency=:currency AND indicator=:indicator AND source='FRED'"""),
                            {"currency": currency, "indicator": indicator}).scalar()
                    if latest:
                        latest_date = datetime.strptime(str(latest)[:10], "%Y-%m-%d").date()
                        series_start = max(datetime(2015, 1, 1).date(),
                                           latest_date - timedelta(days=90)).isoformat()
                    else:
                        series_start = "2015-01-01"
                response = client.get("https://api.stlouisfed.org/fred/series/observations", params={
                    "series_id": sid, "api_key": api_key, "file_type": "json",
                    "observation_start": series_start, "sort_order": "asc"})
                response.raise_for_status()
                payload = response.json()
                rows = []
                for obs in payload.get("observations", []):
                    raw = obs.get("value")
                    if raw in (None, "", "."):
                        continue
                    try:
                        value = float(raw)
                    except (TypeError, ValueError):
                        continue
                    rows.append({
                        "currency": currency, "indicator": indicator, "date": obs["date"],
                        "value": value, "units": units, "frequency": frequency, "source": "FRED",
                        "url": "https://fred.stlouisfed.org/series/" + sid, "fetched": fetched_at})
                if rows:
                    with db() as conn:
                        conn.execute(text("""INSERT INTO macro_observations
                            (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                            VALUES(:currency,:indicator,:date,:value,:units,:frequency,:source,:url,:fetched)
                            ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                            value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), rows)
                saved += len(rows)
                series_results.append({"series_id": sid, "start_date": series_start, "saved_or_updated": len(rows)})
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "FRED rejected the request: " + str(exc.response.status_code))
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "FRED data request failed: " + str(exc))
    return {"saved_or_updated": saved, "series": requested, "series_results": series_results,
            "mode": "incremental_90_day_revision_window" if not start_date else "full_refresh_from_requested_date",
            "provider": "FRED", "fetched_at": fetched_at}



# Eurostat provides free machine-readable euro-area statistics. These are
# aggregate euro-area observations, not a claim that every member-country series
# is identical. Data is stored as evidence only; this endpoint does not change scores.
EUROSTAT_SERIES = {
    "prc_hicp_minr": {
        "indicator": "inflation", "frequency": "Monthly",
        "params": {"freq": "M", "unit": "RCH_A", "coicop18": "TOTAL", "geo": "EA21"},
        "units": "Percent year over year",
    },
    "une_rt_m": {
        "indicator": "unemployment_rate", "frequency": "Monthly",
        "params": {"freq": "M", "s_adj": "SA", "unit": "PC_ACT", "age": "TOTAL", "sex": "T", "geo": "EA21"},
        "units": "Percent of active population",
    },
    "namq_10_gdp": {
        "indicator": "gdp_growth", "frequency": "Quarterly",
        "params": {"freq": "Q", "unit": "CLV_PCH_PRE", "na_item": "B1GQ", "s_adj": "SCA", "geo": "EA21"},
        "units": "Percent change quarter over quarter",
    },
}


def _jsonstat_time_values(payload):
    """Extract (period, value) pairs from a filtered Eurostat JSON-stat 2.0 response."""
    if not isinstance(payload, dict) or payload.get("class") != "dataset":
        raise ValueError("Eurostat response is not a JSON-stat dataset")
    dimensions = payload.get("id") or []
    sizes = payload.get("size") or []
    if len(dimensions) != len(sizes) or "time" not in dimensions:
        raise ValueError("Eurostat response is missing its time dimension")
    time_dimension = dimensions.index("time")
    time_meta = (payload.get("dimension") or {}).get("time", {})
    time_index = (time_meta.get("category") or {}).get("index", {})
    time_codes = {int(position): code for code, position in time_index.items()}
    values = payload.get("value")
    if isinstance(values, dict):
        value_items = [(int(k), v) for k, v in values.items()]
    elif isinstance(values, list):
        value_items = enumerate(values)
    else:
        raise ValueError("Eurostat response has no observation values")
    total = 1
    for size in sizes:
        total *= int(size)
    result = []
    for flat_index, raw in value_items:
        if raw is None or flat_index < 0 or flat_index >= total:
            continue
        remainder = int(flat_index)
        coordinates = [0] * len(sizes)
        for pos in range(len(sizes) - 1, -1, -1):
            coordinates[pos] = remainder % int(sizes[pos])
            remainder //= int(sizes[pos])
        period = time_codes.get(coordinates[time_dimension])
        if not period:
            continue
        try:
            numeric = float(raw)
        except (TypeError, ValueError):
            continue
        # Eurostat monthly/quarterly periods are converted to ISO dates so they
        # fit the existing observation table without inventing a release date.
        if len(period) == 7 and period[4] == "-":
            observation_date = period + "-01"
        elif len(period) == 6 and period[4] == "Q":
            quarter_month = (int(period[5]) - 1) * 3 + 1
            observation_date = f"{period[:4]}-{quarter_month:02d}-01"
        elif len(period) == 7 and period[4:6] == "-Q":
            quarter_month = (int(period[6]) - 1) * 3 + 1
            observation_date = f"{period[:4]}-{quarter_month:02d}-01"
        else:
            continue
        result.append((observation_date, numeric))
    return result


STATCAN_VECTORS = {
    41690973: {"indicator": "consumer_price_index", "units": "Index 2002=100", "frequency": "Monthly"},
    2062815: {"indicator": "unemployment_rate", "units": "Percent", "frequency": "Monthly"},
}


@app.post("/data/ingest/statcan", dependencies=[Depends(require_admin)])
def ingest_statcan(latest_n: int = 36):
    """Import latest CPI and unemployment observations from Statistics Canada's public WDS."""
    if latest_n < 13 or latest_n > 60:
        raise HTTPException(400, "latest_n must be between 13 and 60 to support year-over-year CPI calculation")
    endpoint = "https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods"
    fetched_at = datetime.now(timezone.utc).isoformat()
    saved = 0
    results = []
    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=15.0),
                          headers={"User-Agent": "MarcoIQ/1.0", "Content-Type": "application/json"}) as client:
            response = client.post(endpoint, json=[
                {"vectorId": int(vector_id), "latestN": latest_n}
                for vector_id in STATCAN_VECTORS
            ])
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Statistics Canada returned an unexpected WDS response")
        by_indicator = {}
        requested_ids = list(STATCAN_VECTORS.keys())
        for index, item in enumerate(payload):
            if not isinstance(item, dict):
                results.append({"vector_id": requested_ids[index] if index < len(requested_ids) else None,
                                "status": "provider_error", "details": "Unexpected WDS item type"})
                continue
            obj = item.get("object")
            if not isinstance(obj, dict):
                vector_id = requested_ids[index] if index < len(requested_ids) else None
                spec = STATCAN_VECTORS.get(vector_id)
                results.append({"vector_id": vector_id,
                                "indicator": spec["indicator"] if spec else None,
                                "status": "provider_error", "details": str(obj)[:300]})
                continue
            try:
                vector_id = int(obj.get("vectorId") or requested_ids[index])
            except (TypeError, ValueError):
                vector_id = requested_ids[index] if index < len(requested_ids) else 0
            spec = STATCAN_VECTORS.get(vector_id)
            if not spec:
                continue
            if item.get("status") != "SUCCESS" or int(obj.get("responseStatusCode", 0)) != 0:
                results.append({"vector_id": vector_id, "indicator": spec["indicator"],
                                "status": "provider_error", "details": str(obj)[:300]})
                continue
            points = obj.get("vectorDataPoint") or []
            if not isinstance(points, list):
                results.append({"vector_id": vector_id, "indicator": spec["indicator"],
                                "status": "provider_error", "details": "vectorDataPoint was not a list"})
                continue
            rows = []
            for point in points:
                try:
                    if not isinstance(point, dict):
                        continue
                    value = float(point.get("value"))
                    period = str(point.get("refPer") or point.get("refPerRaw") or "")[:10]
                    datetime.strptime(period, "%Y-%m-%d")
                except (TypeError, ValueError, AttributeError):
                    continue
                rows.append((period, value))
            rows.sort(key=lambda x: x[0])
            by_indicator[spec["indicator"]] = rows
            with db() as conn:
                for period, value in rows:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('CAD',:indicator,:date,:value,:units,:frequency,'Statistics Canada WDS',:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), {
                        "indicator": spec["indicator"], "date": period, "value": value,
                        "units": spec["units"], "frequency": spec["frequency"],
                        "url": "https://www.statcan.gc.ca/en/developers/wds",
                        "fetched": fetched_at})
            saved += len(rows)
            results.append({"vector_id": vector_id, "indicator": spec["indicator"],
                            "saved_or_updated": len(rows),
                            "latest_observation": rows[-1][0] if rows else None,
                            "status": "ok" if rows else "no_observations"})
        # Derive headline CPI inflation from the official CPI index, matching the same
        # month one year earlier. This is an explicit calculation, not a provider series.
        cpi_rows = by_indicator.get("consumer_price_index", [])
        cpi_map = {period[:7]: value for period, value in cpi_rows}
        derived = []
        for period, value in cpi_rows:
            month = period[:7]
            try:
                year, mon = map(int, month.split("-"))
                prior_key = f"{year-1:04d}-{mon:02d}"
                prior = cpi_map.get(prior_key)
                if prior is None or prior == 0:
                    continue
                yoy = (value / prior - 1.0) * 100.0
                derived.append((period, yoy))
            except (ValueError, TypeError):
                continue
        if derived:
            with db() as conn:
                for period, value in derived:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('CAD','inflation',:date,:value,'Percent year over year','Monthly',
                        'Statistics Canada WDS (derived CPI)',:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), {
                        "date": period, "value": value,
                        "units": "Percent year over year",
                        "frequency": "Monthly",
                        "url": "https://www.statcan.gc.ca/en/developers/wds",
                        "fetched": fetched_at})
            saved += len(derived)
        return {"currency": "CAD", "provider": "Statistics Canada Web Data Service",
                "saved_or_updated": saved, "derived_inflation_observations": len(derived),
                "fetched_at": fetched_at, "results": results, "score_updates": True,
                "note": "CPI year-over-year inflation is derived from matched monthly index values. The separate CAD analyzer updates fundamentals and inflation after sufficient national observations and the World Bank GDP baseline are present."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "Statistics Canada rejected the request: " + str(exc.response.status_code))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "Statistics Canada WDS ingestion failed: " + str(exc))
    except Exception as exc:
        # Keep provider/database failures visible to the admin workflow rather
        # than returning an opaque server error. Do not expose credentials.
        raise HTTPException(502, f"Statistics Canada ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


ONS_SERIES = {
    "inflation": {
        "uri": "/economy/inflationandpriceindices/timeseries/d7g7/mm23",
        "units": "Percent year over year",
        "frequency": "Monthly",
    },
    "unemployment_rate": {
        "uri": "/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms",
        "units": "Percent",
        "frequency": "Monthly",
    },
}


def _ons_period_date(label):
    label = str(label or "").strip()
    for fmt in ("%Y %b", "%Y %B"):
        try:
            return datetime.strptime(label, fmt).strftime("%Y-%m-01")
        except ValueError:
            pass
    import re
    match = re.fullmatch(r"(\d{4}) Q([1-4])", label)
    if match:
        return f"{match.group(1)}-{(int(match.group(2))-1)*3+1:02d}-01"
    match = re.fullmatch(r"(\d{4})", label)
    if match:
        return f"{match.group(1)}-01-01"
    return None


@app.post("/data/ingest/ons", dependencies=[Depends(require_admin)])
def ingest_ons(series_name: str | None = None):
    """Import one or both published UK CPI inflation and unemployment series from ONS."""
    if series_name and series_name not in ONS_SERIES:
        raise HTTPException(400, "Unsupported ONS series name")
    series_to_fetch = {series_name: ONS_SERIES[series_name]} if series_name else ONS_SERIES
    base = "https://api.beta.ons.gov.uk/v1/data"
    fetched_at = datetime.now(timezone.utc).isoformat()
    results = []
    saved = 0
    try:
        with httpx.Client(timeout=httpx.Timeout(40.0, connect=12.0),
                          headers={"User-Agent": "MarcoIQ/1.0", "Accept": "application/json"}) as client:
            for indicator, spec in series_to_fetch.items():
                response = client.get(base, params={"uri": spec["uri"]})
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError(f"ONS returned an unexpected response for {indicator}")
                rows = []
                for key in ("months", "quarters", "years"):
                    points = payload.get(key) or []
                    if not isinstance(points, list):
                        continue
                    for point in points:
                        if not isinstance(point, dict):
                            continue
                        period = _ons_period_date(point.get("date") or point.get("label"))
                        try:
                            value = float(point.get("value"))
                        except (TypeError, ValueError):
                            continue
                        if period:
                            rows.append((period, value))
                # Keep the latest ten years per series: enough for macro analysis,
                # while avoiding thousands of individual database round trips.
                rows = sorted({period: value for period, value in rows}.items())[-120:]
                if not rows:
                    results.append({"indicator": indicator, "status": "no_observations"})
                    continue
                params = [{
                    "indicator": indicator, "date": period, "value": value,
                    "units": spec["units"], "frequency": spec["frequency"],
                    "url": "https://www.ons.gov.uk" + spec["uri"] + "/data",
                    "fetched": fetched_at,
                } for period, value in rows]
                with db() as conn:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('GBP',:indicator,:date,:value,:units,:frequency,'UK Office for National Statistics',:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), params)
                saved += len(rows)
                results.append({"indicator": indicator, "status": "ok",
                                "saved_or_updated": len(rows), "latest_observation": rows[-1][0]})
        if saved == 0:
            raise ValueError("ONS returned no usable observations for the configured headline series")
        return {"currency": "GBP", "provider": "UK Office for National Statistics",
                "saved_or_updated": saved, "results": results, "fetched_at": fetched_at,
                "score_updates": True,
                "note": "Official ONS CPI inflation and unemployment are ingested as evidence; the separate /data/analyze/ons endpoint updates GBP fundamentals and inflation after the imports succeed."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "ONS rejected a data request: " + str(exc.response.status_code))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "ONS data ingestion failed: " + str(exc))
    except Exception as exc:
        raise HTTPException(502, f"ONS data ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


@app.post("/data/ingest/statsnz", dependencies=[Depends(require_admin)])
def ingest_statsnz():
    """Import Stats NZ quarterly CPI and seasonally adjusted unemployment from public indicator pages."""
    pages={
        "inflation":{"url":"https://www.stats.govt.nz/indicators/consumers-price-index-cpi/",
                     "row":"CPI all groups (annual)","units":"Percent year over year"},
        "unemployment_rate":{"url":"https://www.stats.govt.nz/indicators/unemployment-rate/",
                             "row":"Total","units":"Percent"},
    }
    fetched_at=datetime.now(timezone.utc).isoformat()
    month_map={"Mar":3,"Jun":6,"Sep":9,"Sept":9,"Dec":12}
    def extract_series(page_text,row_label):
        decoded=unescape(page_text)
        for match in re.finditer(r'"GraphCsvData"\s*:\s*"((?:\\.|[^"\\])*)"',decoded,re.S):
            try:
                csv_text=json.loads('"'+match.group(1)+'"')
            except (TypeError,ValueError):
                continue
            if row_label not in csv_text:
                continue
            table=list(csv.reader(csv_text.splitlines()))
            if not table:
                continue
            headers=table[0]
            target=next((row for row in table[1:] if row and row[0].strip()==row_label),None)
            if target is None:
                continue
            observations=[]
            for label,value in zip(headers[1:],target[1:]):
                try:
                    month_text,year_text=label.strip().split("-")
                    month=month_map[month_text]
                    year=2000+int(year_text)
                    period=f"{year:04d}-{month:02d}-01"
                    observations.append((period,float(value)))
                except (KeyError,TypeError,ValueError):
                    continue
            if observations:
                return sorted(observations)
        raise ValueError(f"Stats NZ page did not expose the expected '{row_label}' time series")

    try:
        with httpx.Client(timeout=httpx.Timeout(90.0,connect=20.0),
                          headers={"User-Agent":"MarcoIQ/1.0","Accept":"text/html,application/xhtml+xml"}) as client:
            parsed={}
            for indicator,spec in pages.items():
                response=client.get(spec["url"])
                response.raise_for_status()
                rows=extract_series(response.text,spec["row"])[-120:]
                parsed[indicator]=(rows,spec)
        saved=0
        results=[]
        with db() as conn:
            for indicator,(rows,spec) in parsed.items():
                for period,value in rows:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('NZD',:indicator,:date,:value,:units,'Quarterly',
                        'Stats NZ official indicator pages',:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency='Quarterly',source_url=:url,fetched_at=:fetched"""),{
                        "indicator":indicator,"date":period,"value":value,
                        "units":spec["units"],"url":spec["url"],"fetched":fetched_at})
                saved+=len(rows)
                results.append({"indicator":indicator,"status":"ok",
                                "saved_or_updated":len(rows),
                                "latest_observation":rows[-1][0],
                                "latest_value":rows[-1][1],"frequency":"Quarterly"})
        if saved==0:
            raise ValueError("Stats NZ returned no usable CPI or unemployment observations")
        return {"currency":"NZD","provider":"Stats NZ",
                "saved_or_updated":saved,"results":results,"fetched_at":fetched_at,
                "score_updates":True,
                "note":"Quarterly CPI annual change and seasonally adjusted unemployment are extracted from Stats NZ's public indicator pages. No API key is required; a separate NZD analyzer combines them with annual World Bank GDP."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502,"Stats NZ rejected a data request: "+str(exc.response.status_code))
    except (httpx.HTTPError,ValueError,KeyError,TypeError) as exc:
        raise HTTPException(502,"Stats NZ data ingestion failed: "+str(exc))
    except Exception as exc:
        raise HTTPException(502,f"Stats NZ data ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


@app.post("/data/ingest/estat-jp", dependencies=[Depends(require_admin)])
def ingest_estat_jp():
    """Import Japan monthly all-items CPI and seasonally adjusted unemployment."""
    cpi_url="https://www.e-stat.go.jp/en/stat-search/file-download?fileKind=1&statInfId=000040482956"
    api_url="https://dashboard.e-stat.go.jp/api/1.0/Json/getData"
    indicator_code="0301010000020020010"
    fetched_at=datetime.now(timezone.utc).isoformat()
    try:
        with httpx.Client(timeout=httpx.Timeout(90.0,connect=20.0),
                          headers={"User-Agent":"MarcoIQ/1.0","Accept":"*/*"}) as client:
            cpi_response=client.get(cpi_url)
            cpi_response.raise_for_status()
            unemployment_response=client.get(api_url,params={
                "Lang":"EN","IndicatorCode":indicator_code,"RegionalRank":"2",
                "Cycle":"1","IsSeasonalAdjustment":"2","MetaGetFlg":"Y",
                "SectionHeaderFlg":"1"})
            unemployment_response.raise_for_status()
            unemployment_payload=unemployment_response.json()

        cpi_rows=[]
        csv_text=cpi_response.content.decode("cp932",errors="replace")
        for row in csv.reader(csv_text.splitlines()):
            if len(row)<2:
                continue
            period=row[0].strip()
            if len(period)!=6 or not period.isdigit():
                continue
            try:
                date=datetime.strptime(period,"%Y%m").date().isoformat()
                value=float(row[1])  # All items, percentage change over the year
            except (TypeError,ValueError):
                continue
            cpi_rows.append((date,value))
        cpi_rows=sorted(cpi_rows)[-120:]

        result=unemployment_payload.get("GET_STATS",{}).get("RESULT",{})
        if str(result.get("status"))!="0":
            raise ValueError("Japan Statistics Dashboard API did not return success")
        data=unemployment_payload.get("GET_STATS",{}).get("STATISTICAL_DATA",{}).get("DATA_INF",{}).get("DATA_OBJ",[])
        if isinstance(data,dict):
            data=[data]
        unemployment_rows=[]
        for item in data:
            value_obj=item.get("VALUE",{})
            period=str(value_obj.get("@time",""))
            try:
                date=datetime.strptime(period[:6],"%Y%m").date().isoformat()
                value=float(value_obj.get("$"))
            except (TypeError,ValueError):
                continue
            unemployment_rows.append((date,value))
        unemployment_rows=sorted(unemployment_rows)[-120:]

        if not cpi_rows or not unemployment_rows:
            raise ValueError("Japan e-Stat returned no usable CPI or unemployment observations")
        saved=0
        results=[]
        with db() as conn:
            for indicator,rows,units,source,source_url in [
                ("inflation",cpi_rows,"Percent year over year",
                 "Statistics Bureau of Japan CPI (e-Stat CSV)",cpi_url),
                ("unemployment_rate",unemployment_rows,"Percent",
                 "Statistics Dashboard e-Stat unemployment (seasonally adjusted)",api_url),
            ]:
                for period,value in rows:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('JPY',:indicator,:date,:value,:units,'Monthly',:source,:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency='Monthly',source_url=:url,fetched_at=:fetched"""),{
                        "indicator":indicator,"date":period,"value":value,"units":units,
                        "source":source,"url":source_url,"fetched":fetched_at})
                saved+=len(rows)
                results.append({"indicator":indicator,"status":"ok",
                                "saved_or_updated":len(rows),
                                "latest_observation":rows[-1][0],
                                "latest_value":rows[-1][1]})
        return {"currency":"JPY","provider":"Statistics Bureau of Japan / Statistics Dashboard e-Stat",
                "saved_or_updated":saved,"results":results,"fetched_at":fetched_at,
                "score_updates":True,
                "note":"All-items CPI annual change is read from the public 2025-base e-Stat CSV; unemployment is the monthly seasonally adjusted national series from the no-registration Statistics Dashboard API.",
                "attribution":"This service uses the API feature of Statistics Dashboard, but the contents of this service are not guaranteed by the Statistics Bureau of Japan."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502,"Japan e-Stat rejected a data request: "+str(exc.response.status_code))
    except (httpx.HTTPError,ValueError,KeyError,TypeError) as exc:
        raise HTTPException(502,"Japan e-Stat data ingestion failed: "+str(exc))
    except Exception as exc:
        raise HTTPException(502,f"Japan e-Stat data ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


@app.post("/data/ingest/abs", dependencies=[Depends(require_admin)])
def ingest_abs():
    """Import official Australian monthly CPI inflation and unemployment series."""
    base = "https://data.api.abs.gov.au/rest/data/ABS"
    specs = {
        "inflation": {"dataset":"CPI","key":"3.10001.10.50.M",
                      "units":"Percent year over year","frequency":"Monthly"},
        "unemployment_rate": {"dataset":"LF","key":"M13.3.1599.20.AUS.M",
                              "units":"Percent","frequency":"Monthly"},
    }
    fetched_at=datetime.now(timezone.utc).isoformat()
    saved=0
    results=[]
    try:
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=20.0),
                          headers={"User-Agent":"MarcoIQ/1.0",
                                   "Accept":"application/vnd.sdmx.data+csv;labels=both"}) as client:
            for indicator,spec in specs.items():
                url=f"{base},{spec['dataset']}/{spec['key']}"
                response=client.get(url,params={"startPeriod":"2015-01","format":"csv"})
                response.raise_for_status()
                rows=[]
                reader=csv.DictReader(response.text.splitlines())
                for point in reader:
                    period=point.get("TIME_PERIOD: Time Period") or point.get("TIME_PERIOD")
                    raw=point.get("OBS_VALUE")
                    try:
                        date=datetime.strptime(period,"%Y-%m").date().isoformat()
                        value=float(raw)
                    except (TypeError,ValueError):
                        continue
                    rows.append((date,value))
                rows=sorted({date:value for date,value in rows}.items())[-120:]
                if not rows:
                    results.append({"indicator":indicator,"status":"no_observations"})
                    continue
                params=[{
                    "indicator":indicator,"date":period,"value":value,
                    "units":spec["units"],"frequency":spec["frequency"],
                    "url":str(response.url),"fetched":fetched_at,
                } for period,value in rows]
                with db() as conn:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('AUD',:indicator,:date,:value,:units,:frequency,
                        'Australian Bureau of Statistics Data API',:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""),params)
                saved+=len(rows)
                results.append({"indicator":indicator,"status":"ok",
                                "saved_or_updated":len(rows),
                                "latest_observation":rows[-1][0],
                                "latest_value":rows[-1][1]})
        if saved==0:
            raise ValueError("ABS returned no usable CPI or unemployment observations")
        return {"currency":"AUD","provider":"Australian Bureau of Statistics",
                "saved_or_updated":saved,"results":results,"fetched_at":fetched_at,
                "score_updates":True,
                "note":"Headline All Groups CPI year-over-year change and Australia-wide seasonally adjusted unemployment are imported monthly. A separate AUD analyzer combines these with annual World Bank GDP."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502,"ABS rejected a data request: "+str(exc.response.status_code))
    except (httpx.HTTPError,ValueError,KeyError,TypeError) as exc:
        raise HTTPException(502,"ABS data ingestion failed: "+str(exc))
    except Exception as exc:
        raise HTTPException(502,f"ABS data ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


@app.post("/data/ingest/fso-ch", dependencies=[Depends(require_admin)])
def ingest_fso_ch():
    """Import Swiss FSO monthly CPI and quarterly ILO unemployment observations."""
    from openpyxl import load_workbook

    fetched_at = datetime.now(timezone.utc).isoformat()
    unemployment_url = "https://dam-api.bfs.admin.ch/hub/api/dam/assets/36891043/master"
    cpi_url = "https://dam-api.bfs.admin.ch/hub/api/dam/assets/37071044/master"
    try:
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=20.0),
                          headers={"User-Agent": "MarcoIQ/1.0", "Accept": "*/*"}) as client:
            unemployment_response = client.get(unemployment_url)
            unemployment_response.raise_for_status()
            unemployment_payload = unemployment_response.json()
            cpi_response = client.get(cpi_url)
            cpi_response.raise_for_status()

        unemployment_rows = []
        for point in unemployment_payload.get("data", []):
            if point.get("category") != "seasonallyAdjustedValues":
                continue
            try:
                period = datetime.strptime(point.get("date", ""), "%d.%m.%Y").date().isoformat()
                value = float(point.get("value"))
            except (TypeError, ValueError):
                continue
            unemployment_rows.append((period, value))
        unemployment_rows = sorted(unemployment_rows)[-60:]

        workbook = load_workbook(BytesIO(cpi_response.content), read_only=True, data_only=True)
        if "Index_m" not in workbook.sheetnames:
            raise ValueError("Swiss FSO CPI workbook is missing its Index_m sheet")
        sheet = workbook["Index_m"]
        cpi_rows = []
        for row in sheet.iter_rows(min_row=5, values_only=True):
            if len(row) < 15 or not isinstance(row[0], datetime):
                continue
            try:
                period = row[0].date().isoformat()
                value = float(row[14])
            except (TypeError, ValueError):
                continue
            cpi_rows.append((period, value))
        workbook.close()
        cpi_rows = sorted(cpi_rows)[-120:]

        if not unemployment_rows or not cpi_rows:
            raise ValueError("Swiss FSO returned no usable CPI or seasonally adjusted unemployment observations")

        saved = 0
        results = []
        with db() as conn:
            for indicator, rows, units, frequency, source, source_url in [
                ("unemployment_rate", unemployment_rows, "Percent", "Quarterly",
                 "Swiss FSO ILO unemployment (seasonally adjusted)", unemployment_url),
                ("inflation", cpi_rows, "Percent year over year", "Monthly",
                 "Swiss FSO CPI (annual change)", cpi_url),
            ]:
                for period, value in rows:
                    conn.execute(text("""INSERT INTO macro_observations
                        (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                        VALUES('CHF',:indicator,:date,:value,:units,:frequency,:source,:url,:fetched)
                        ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                        value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), {
                        "indicator": indicator, "date": period, "value": value,
                        "units": units, "frequency": frequency, "source": source,
                        "url": source_url, "fetched": fetched_at})
                saved += len(rows)
                results.append({"indicator": indicator, "status": "ok",
                                "saved_or_updated": len(rows),
                                "latest_observation": rows[-1][0],
                                "latest_value": rows[-1][1], "frequency": frequency})
        return {"currency": "CHF", "provider": "Swiss Federal Statistical Office",
                "saved_or_updated": saved, "results": results, "fetched_at": fetched_at,
                "score_updates": True,
                "note": "Monthly CPI year-over-year change comes from the FSO Index_m workbook; unemployment is the seasonally adjusted ILO quarterly series. A separate CHF analyzer combines these with annual World Bank GDP."}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "Swiss FSO rejected a data request: " + str(exc.response.status_code))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "Swiss FSO data ingestion failed: " + str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Swiss FSO data ingestion failed ({type(exc).__name__}): {str(exc)[:240]}")


@app.post("/data/analyze/ons", dependencies=[Depends(require_admin)])
def analyze_ons():
    """Update GBP fundamentals and inflation pillars from official ONS data."""
    with db() as conn:
        unemployment = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='GBP' AND indicator='unemployment_rate'
              AND source='UK Office for National Statistics'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='GBP' AND indicator='inflation'
              AND source='UK Office for National Statistics'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='GBP' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment) < 2 or not inflation or not gdp:
            return {"currency":"GBP","status":"insufficient_data",
                    "requirements":{"monthly_unemployment_observations":2,
                                    "monthly_cpi_inflation_observations":1,
                                    "worldbank_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u <= -0.5 else
                             1.0 if delta_u <= -0.2 else
                             -2.0 if delta_u >= 0.5 else
                             -1.0 if delta_u >= 0.2 else 0.0)
        gdp_value=float(gdp["value"])
        gdp_signal=_growth_signal(gdp_value)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # Bank of England 2% CPI target: this is policy pressure, not welfare.
        inflation_signal=(2.0 if latest_inflation >= 3.5 else
                          1.0 if latest_inflation >= 2.5 else
                          0.0 if latest_inflation >= 1.5 else
                          -1.0 if latest_inflation >= 1.0 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='GBP'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional GBP national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and monthly ONS unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"ONS headline CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the Bank of England's 2% target. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; inflation measures potential policy pressure. "
              "GBP yields, market expectations and central-bank guidance are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='GBP'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"GBP","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score. GDP is annual World Bank data; this is not a full BoE expectations or yield-spread model."}


@app.post("/data/analyze/statsnz", dependencies=[Depends(require_admin)])
def analyze_statsnz():
    """Update NZD fundamentals and inflation pillars from official Stats NZ data."""
    with db() as conn:
        unemployment=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='NZD' AND indicator='unemployment_rate'
              AND source='Stats NZ official indicator pages'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='NZD' AND indicator='inflation'
              AND source='Stats NZ official indicator pages'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='NZD' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment)<2 or not inflation or not gdp:
            return {"currency":"NZD","status":"insufficient_data",
                    "requirements":{"quarterly_unemployment_observations":2,
                                    "quarterly_cpi_inflation_observations":1,
                                    "worldbank_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u<=-0.5 else
                             1.0 if delta_u<=-0.2 else
                             -2.0 if delta_u>=0.5 else
                             -1.0 if delta_u>=0.2 else 0.0)
        gdp_value=float(gdp["value"])
        gdp_signal=_growth_signal(gdp_value)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # RBNZ target band is 1-3% over the medium term; this scores policy pressure.
        inflation_signal=(2.0 if latest_inflation>=4.0 else
                          1.0 if latest_inflation>=3.0 else
                          0.0 if latest_inflation>=1.0 else
                          -1.0 if latest_inflation>=0.5 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='NZD'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional NZD national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and quarterly seasonally adjusted Stats NZ unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"Stats NZ all-groups CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the RBNZ's 1-3% target band. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior quarter. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; NZD yields and RBNZ guidance are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='NZD'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"NZD","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score. GDP is annual World Bank data; this is not a complete RBNZ expectations or yield-spread model."}


@app.post("/data/analyze/estat-jp", dependencies=[Depends(require_admin)])
def analyze_estat_jp():
    """Update JPY fundamentals and inflation pillars from official Japanese data."""
    with db() as conn:
        unemployment=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='JPY' AND indicator='unemployment_rate'
              AND source='Statistics Dashboard e-Stat unemployment (seasonally adjusted)'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='JPY' AND indicator='inflation'
              AND source='Statistics Bureau of Japan CPI (e-Stat CSV)'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='JPY' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment)<2 or not inflation or not gdp:
            return {"currency":"JPY","status":"insufficient_data",
                    "requirements":{"monthly_unemployment_observations":2,
                                    "monthly_cpi_inflation_observations":1,
                                    "worldbank_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u<=-0.5 else
                             1.0 if delta_u<=-0.2 else
                             -2.0 if delta_u>=0.5 else
                             -1.0 if delta_u>=0.2 else 0.0)
        gdp_value=float(gdp["value"])
        gdp_signal=_growth_signal(gdp_value)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # BOJ's 2% price-stability target: score policy pressure, not welfare.
        inflation_signal=(2.0 if latest_inflation>=3.0 else
                          1.0 if latest_inflation>=2.5 else
                          0.0 if latest_inflation>=1.5 else
                          -1.0 if latest_inflation>=1.0 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='JPY'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional JPY national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and monthly seasonally adjusted Japan unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"Japan all-items CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the BOJ's 2% price-stability target. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; JPY yields and BOJ guidance are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='JPY'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"JPY","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score. GDP is annual World Bank data; this is not a complete BOJ expectations or yield-spread model."}


@app.post("/data/analyze/abs", dependencies=[Depends(require_admin)])
def analyze_abs():
    """Update AUD fundamentals and inflation pillars from official ABS data."""
    with db() as conn:
        unemployment=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='AUD' AND indicator='unemployment_rate'
              AND source='Australian Bureau of Statistics Data API'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='AUD' AND indicator='inflation'
              AND source='Australian Bureau of Statistics Data API'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='AUD' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment)<2 or not inflation or not gdp:
            return {"currency":"AUD","status":"insufficient_data",
                    "requirements":{"monthly_unemployment_observations":2,
                                    "monthly_cpi_inflation_observations":1,
                                    "worldbank_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u<=-0.5 else
                             1.0 if delta_u<=-0.2 else
                             -2.0 if delta_u>=0.5 else
                             -1.0 if delta_u>=0.2 else 0.0)
        gdp_value=float(gdp["value"])
        gdp_signal=_growth_signal(gdp_value)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # RBA target band is 2-3% over time; this scores policy pressure.
        inflation_signal=(2.0 if latest_inflation>=4.0 else
                          1.0 if latest_inflation>=3.0 else
                          0.0 if latest_inflation>=2.0 else
                          -1.0 if latest_inflation>=1.5 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='AUD'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional AUD national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and monthly ABS unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"ABS All Groups CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the RBA's 2-3% target band. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; AUD yields and RBA guidance are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='AUD'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"AUD","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score. GDP is annual World Bank data; this is not a complete RBA expectations or yield-spread model."}


@app.post("/data/analyze/fso-ch", dependencies=[Depends(require_admin)])
def analyze_fso_ch():
    """Update CHF fundamentals and inflation pillars from official Swiss FSO data."""
    with db() as conn:
        unemployment = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CHF' AND indicator='unemployment_rate'
              AND source='Swiss FSO ILO unemployment (seasonally adjusted)'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CHF' AND indicator='inflation'
              AND source='Swiss FSO CPI (annual change)'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CHF' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment) < 2 or not inflation or not gdp:
            return {"currency":"CHF","status":"insufficient_data",
                    "requirements":{"quarterly_unemployment_observations":2,
                                    "monthly_cpi_inflation_observations":1,
                                    "worldbank_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u <= -0.5 else
                             1.0 if delta_u <= -0.2 else
                             -2.0 if delta_u >= 0.5 else
                             -1.0 if delta_u >= 0.2 else 0.0)
        gdp_value=float(gdp["value"])
        gdp_signal=_growth_signal(gdp_value)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # SNB price stability is defined as CPI inflation below 2% year over year.
        inflation_signal=(2.0 if latest_inflation >= 3.0 else
                          1.0 if latest_inflation >= 2.0 else
                          0.0 if latest_inflation >= 0.0 else
                          -1.0 if latest_inflation >= -0.5 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='CHF'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional CHF national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and quarterly Swiss ILO unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"Swiss CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the SNB's below-2% price-stability definition. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; unemployment is quarterly. CHF yields and SNB guidance "
              "are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='CHF'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"CHF","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score. GDP is annual World Bank data; unemployment is quarterly; this is not a complete SNB expectations or yield-spread model."}


@app.post("/data/analyze/statcan", dependencies=[Depends(require_admin)])
def analyze_statcan():
    """Update CAD fundamentals and inflation pillars from official monthly StatCan data."""
    with db() as conn:
        unemployment = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CAD' AND indicator='unemployment_rate'
              AND source='Statistics Canada WDS' ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CAD' AND indicator='inflation'
              AND source='Statistics Canada WDS (derived CPI)'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp = conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='CAD' AND indicator='gdp_growth' AND source='World Bank WDI'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment) < 2 or not inflation or not gdp:
            return {"currency": "CAD", "status": "insufficient_data",
                    "requirements": {"monthly_unemployment_observations": 2,
                                     "derived_cpi_inflation_observations": 1,
                                     "worldbank_gdp_observation": True},
                    "available": {"unemployment": len(unemployment),
                                  "inflation": len(inflation), "gdp": bool(gdp)},
                    "score_updates": False}
        latest_u = float(unemployment[0]["value"])
        prior_u = float(unemployment[1]["value"])
        delta_u = latest_u - prior_u
        unemployment_signal = (2.0 if delta_u <= -0.5 else 1.0 if delta_u <= -0.2
                               else -2.0 if delta_u >= 0.5 else -1.0 if delta_u >= 0.2 else 0.0)
        gdp_value = float(gdp["value"])
        gdp_signal = _growth_signal(gdp_value)
        fundamentals = round((unemployment_signal + gdp_signal) / 2.0, 2)
        latest_inflation = float(inflation[0]["value"])
        # Bank of Canada 2% target midpoint: this measures policy pressure,
        # not whether higher inflation is intrinsically positive for CAD.
        inflation_signal = (2.0 if latest_inflation >= 3.5 else
                            1.0 if latest_inflation >= 2.5 else
                            0.0 if latest_inflation >= 1.5 else
                            -1.0 if latest_inflation >= 1.0 else -2.0)
        prior_inflation = float(inflation[1]["value"]) if len(inflation) >= 2 else None
        momentum = latest_inflation - prior_inflation if prior_inflation is not None else None
        score_row = conn.execute(text("SELECT pillars FROM scores WHERE currency='CAD'")).mappings().first()
        pillars = json.loads(score_row["pillars"]) if score_row else {k: 0 for k in PILLARS}
        previous = weighted(pillars)
        pillars["fundamentals"] = fundamentals
        pillars["inflation"] = inflation_signal
        now = datetime.now(timezone.utc).isoformat()
        explanation = (
            "Provisional CAD national-data assessment. "
            f"Fundamentals combine annual World Bank GDP growth ({gdp_value:.2f}% in {gdp['observation_date'][:4]}, "
            f"signal {gdp_signal:+.1f}) and monthly Statistics Canada unemployment "
            f"({latest_u:.2f}% versus {prior_u:.2f}%, signal {unemployment_signal:+.1f}). "
            f"Headline CPI inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the Bank of Canada's 2% target midpoint. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "GDP remains annual and delayed; the inflation pillar measures potential policy pressure, "
              "not a direct positive/negative welfare score. CAD yields, market expectations and central-bank "
              "guidance are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='CAD'"""), {
            "pillars": json.dumps(pillars), "previous": previous, "updated": now,
            "explanation": explanation})
        return {"currency": "CAD", "status": "updated",
                "fundamentals_score": fundamentals, "inflation_score": inflation_signal,
                "previous_total_score": previous, "new_total_score": weighted(pillars),
                "stance": stance(weighted(pillars)),
                "signals": {"gdp_growth": gdp_signal, "unemployment_change": unemployment_signal},
                "inflation_yoy": latest_inflation, "inflation_momentum_pp": momentum,
                "explanation": explanation,
                "warning": "Provisional rules-based score. GDP is annual World Bank data; monthly national GDP is not yet connected."}


@app.get("/data/national/catalog")
def national_data_catalog():
    return {
        "provider": "Official national statistical agencies",
        "available": [{
            "currency": "EUR", "provider": "Eurostat", "geography": "EA21 (21-country euro-area aggregate)",
            "series": [{"dataset": code, "indicator": spec["indicator"],
                        "frequency": spec["frequency"], "units": spec["units"]}
                       for code, spec in EUROSTAT_SERIES.items()],
            "api": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/eurostat endpoint updates EUR fundamentals and inflation from monthly unemployment/HICP and quarterly GDP.",
        }, {
            "currency": "GBP", "provider": "UK Office for National Statistics", "geography": "United Kingdom",
            "series": [{"cdid": "D7G7", "indicator": "inflation", "frequency": "Monthly", "units": "Percent year over year"},
                       {"cdid": "MGSX", "indicator": "unemployment_rate", "frequency": "Monthly", "units": "Percent"}],
            "api": "https://api.beta.ons.gov.uk/v1/data",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/ons endpoint updates GBP fundamentals and inflation pillars from official ONS monthly unemployment/CPI plus annual World Bank GDP.",
        }, {
            "currency": "CAD", "provider": "Statistics Canada Web Data Service", "geography": "Canada",
            "series": [{"vector_id": str(vector_id), **spec}
                       for vector_id, spec in STATCAN_VECTORS.items()],
            "api": "https://www150.statcan.gc.ca/t1/wds/rest/",
            "derived_series": ["inflation (year-over-year CPI index calculation)"],
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/statcan endpoint updates CAD fundamentals and inflation pillars after sufficient observations are present.",
        }, {
            "currency": "CHF", "provider": "Swiss Federal Statistical Office", "geography": "Switzerland",
            "series": [{"asset_id": "37071044", "indicator": "inflation", "frequency": "Monthly", "units": "Percent year over year"},
                       {"asset_id": "36891043", "indicator": "unemployment_rate", "frequency": "Quarterly", "units": "Percent, seasonally adjusted"}],
            "api": "https://dam-api.bfs.admin.ch/hub/api/dam/assets/{asset_id}/master",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/fso-ch endpoint updates CHF fundamentals and inflation from official FSO CPI and ILO unemployment data plus annual World Bank GDP.",
        }, {
            "currency": "AUD", "provider": "Australian Bureau of Statistics", "geography": "Australia",
            "series": [{"dataset": "CPI", "series_key": "3.10001.10.50.M", "indicator": "inflation", "frequency": "Monthly", "units": "Percent year over year"},
                       {"dataset": "LF", "series_key": "M13.3.1599.20.AUS.M", "indicator": "unemployment_rate", "frequency": "Monthly", "units": "Percent, seasonally adjusted"}],
            "api": "https://data.api.abs.gov.au/rest/data/",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/abs endpoint updates AUD fundamentals and inflation from official monthly CPI/unemployment plus annual World Bank GDP.",
        }, {
            "currency": "JPY", "provider": "Statistics Bureau of Japan / Statistics Dashboard e-Stat", "geography": "Japan",
            "series": [{"file_id": "000040482956", "indicator": "inflation", "frequency": "Monthly", "units": "Percent year over year"},
                       {"indicator_code": "0301010000020020010", "indicator": "unemployment_rate", "frequency": "Monthly", "units": "Percent, seasonally adjusted"}],
            "api": "https://dashboard.e-stat.go.jp/api/1.0/Json/getData",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/estat-jp endpoint updates JPY fundamentals and inflation from official monthly CPI and seasonally adjusted unemployment plus annual World Bank GDP.",
            "attribution": "This service uses the API feature of Statistics Dashboard, but the contents of this service are not guaranteed by the Statistics Bureau of Japan.",
        }, {
            "currency": "NZD", "provider": "Stats NZ", "geography": "New Zealand",
            "series": [{"indicator": "inflation", "frequency": "Quarterly", "units": "Percent year over year", "series": "CPI all groups (annual)"},
                       {"indicator": "unemployment_rate", "frequency": "Quarterly", "units": "Percent, seasonally adjusted", "series": "Total"}],
            "api": "https://www.stats.govt.nz/indicators/",
            "score_updates": True,
            "score_update_method": "Separate /data/analyze/statsnz endpoint updates NZD fundamentals and inflation from official quarterly CPI/unemployment indicators plus annual World Bank GDP.",
        }],
        "planned": [],
        "note": "Eurostat, ONS, Statistics Canada, Swiss FSO, ABS, Japan Statistics Dashboard and Stats NZ observations feed separate provisional EUR/GBP/CAD/CHF/AUD/JPY/NZD analyzers.",
    }


@app.post("/data/ingest/eurostat", dependencies=[Depends(require_admin)])
def ingest_eurostat():
    """Fetch latest euro-area HICP, unemployment and GDP observations from Eurostat."""
    saved = 0
    results = []
    fetched_at = datetime.now(timezone.utc).isoformat()
    base = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
    try:
        with httpx.Client(timeout=35, follow_redirects=True) as client:
            for dataset, spec in EUROSTAT_SERIES.items():
                params = {**spec["params"], "lang": "EN", "lastTimePeriod": "24"}
                response = client.get(base + dataset, params=params)
                response.raise_for_status()
                payload = response.json()
                observations = _jsonstat_time_values(payload)
                if not observations:
                    results.append({"dataset": dataset, "indicator": spec["indicator"],
                                    "saved": 0, "status": "no_observations"})
                    continue
                source_url = str(response.url)
                with db() as conn:
                    for observation_date, value in observations:
                        conn.execute(text("""INSERT INTO macro_observations
                            (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                            VALUES(:currency,:indicator,:date,:value,:units,:frequency,:source,:url,:fetched)
                            ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                            value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), {
                            "currency": "EUR", "indicator": spec["indicator"],
                            "date": observation_date, "value": value, "units": spec["units"],
                            "frequency": spec["frequency"], "source": "Eurostat",
                            "url": source_url, "fetched": fetched_at})
                        saved += 1
                results.append({"dataset": dataset, "indicator": spec["indicator"],
                                "saved": len(observations), "latest_observation": observations[-1][0],
                                "status": "ok"})
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "Eurostat rejected a data request: " + str(exc.response.status_code))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "Eurostat data ingestion failed: " + str(exc))
    return {"currency": "EUR", "provider": "Eurostat", "saved_or_updated": saved,
            "fetched_at": fetched_at, "results": results,
            "score_updates": True,
            "note": "Eurostat HICP inflation, monthly unemployment and quarterly GDP feed the provisional EUR analyzer."}


@app.post("/data/analyze/eurostat", dependencies=[Depends(require_admin)])
def analyze_eurostat():
    """Update EUR fundamentals and inflation pillars from official Eurostat data."""
    with db() as conn:
        unemployment=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='EUR' AND indicator='unemployment_rate' AND source='Eurostat'
            ORDER BY observation_date DESC LIMIT 3""")).mappings().all()
        inflation=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='EUR' AND indicator='inflation' AND source='Eurostat'
            ORDER BY observation_date DESC LIMIT 4""")).mappings().all()
        gdp=conn.execute(text("""SELECT observation_date,value FROM macro_observations
            WHERE currency='EUR' AND indicator='gdp_growth' AND source='Eurostat'
            ORDER BY observation_date DESC LIMIT 1""")).mappings().first()
        if len(unemployment)<2 or not inflation or not gdp:
            return {"currency":"EUR","status":"insufficient_data",
                    "requirements":{"monthly_unemployment_observations":2,
                                    "monthly_hicp_inflation_observations":1,
                                    "quarterly_gdp_observation":True},
                    "available":{"unemployment":len(unemployment),
                                 "inflation":len(inflation),"gdp":bool(gdp)},
                    "score_updates":False}
        latest_u=float(unemployment[0]["value"])
        prior_u=float(unemployment[1]["value"])
        delta_u=latest_u-prior_u
        unemployment_signal=(2.0 if delta_u<=-0.5 else
                             1.0 if delta_u<=-0.2 else
                             -2.0 if delta_u>=0.5 else
                             -1.0 if delta_u>=0.2 else 0.0)
        gdp_value=float(gdp["value"])
        # Eurostat GDP input is quarterly q/q growth, not annual y/y growth.
        gdp_signal=(2.0 if gdp_value>=1.0 else
                    1.0 if gdp_value>=0.3 else
                    0.0 if gdp_value>=0.0 else
                    -2.0 if gdp_value<=-1.0 else
                    -1.0 if gdp_value<=-0.3 else 0.0)
        fundamentals=round((unemployment_signal+gdp_signal)/2.0,2)
        latest_inflation=float(inflation[0]["value"])
        # ECB 2% medium-term target: this measures policy pressure.
        inflation_signal=(2.0 if latest_inflation>=3.5 else
                          1.0 if latest_inflation>=2.5 else
                          0.0 if latest_inflation>=1.5 else
                          -1.0 if latest_inflation>=1.0 else -2.0)
        prior_inflation=float(inflation[1]["value"]) if len(inflation)>=2 else None
        momentum=latest_inflation-prior_inflation if prior_inflation is not None else None
        score_row=conn.execute(text("SELECT pillars FROM scores WHERE currency='EUR'")).mappings().first()
        pillars=json.loads(score_row["pillars"]) if score_row else {k:0 for k in PILLARS}
        previous=weighted(pillars)
        pillars["fundamentals"]=fundamentals
        pillars["inflation"]=inflation_signal
        now=datetime.now(timezone.utc).isoformat()
        explanation=(
            "Provisional EUR national-data assessment. "
            f"Euro-area quarterly GDP growth is {gdp_value:.2f}% q/q in {gdp['observation_date'][:7]} "
            f"(signal {gdp_signal:+.1f}); monthly unemployment is {latest_u:.2f}% versus "
            f"{prior_u:.2f}% (signal {unemployment_signal:+.1f}). "
            f"Eurostat HICP inflation is {latest_inflation:.2f}% y/y; policy-pressure signal "
            f"{inflation_signal:+.1f} relative to the ECB's 2% medium-term target. "
            + (f"Inflation changed {momentum:+.2f} percentage points from the prior month. "
               if momentum is not None else "")
            + "Euro-area aggregate data is used; national member-state dispersion, EUR yields and ECB guidance "
              "are assessed separately."
        )
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='EUR'"""),{
            "pillars":json.dumps(pillars),"previous":previous,"updated":now,
            "explanation":explanation})
        return {"currency":"EUR","status":"updated",
                "fundamentals_score":fundamentals,"inflation_score":inflation_signal,
                "previous_total_score":previous,"new_total_score":weighted(pillars),
                "stance":stance(weighted(pillars)),
                "signals":{"gdp_growth_qoq":gdp_signal,"unemployment_change":unemployment_signal},
                "inflation_yoy":latest_inflation,"inflation_momentum_pp":momentum,
                "explanation":explanation,
                "warning":"Provisional rules-based score using euro-area aggregates. It is not a full ECB expectations or yield-spread model."}


def _growth_signal(value):
    """Map year-over-year growth into a conservative -5..+5 macro signal."""
    if value >= 4: return 3.0
    if value >= 2: return 2.0
    if value >= 0.5: return 1.0
    if value <= -3: return -3.0
    if value <= -1.5: return -2.0
    if value <= -0.5: return -1.0
    return 0.0

def _get_macro_series(conn, indicator, limit=30):
    return conn.execute(text("""SELECT observation_date,value FROM macro_observations
        WHERE currency='USD' AND indicator=:indicator
        ORDER BY observation_date DESC LIMIT :limit"""),
        {"indicator": indicator, "limit": limit}).mappings().all()

def _yoy_change(rows):
    if len(rows) < 2: return None
    latest = rows[0]
    latest_date = datetime.strptime(latest["observation_date"], "%Y-%m-%d").date()
    target = latest_date - timedelta(days=365)
    prior = None
    for row in rows[1:]:
        row_date = datetime.strptime(row["observation_date"], "%Y-%m-%d").date()
        if row_date <= target:
            prior = row
            break
    if prior is None or float(prior["value"]) == 0: return None
    return (float(latest["value"]) / float(prior["value"]) - 1) * 100

def _gdp_qoq_annualized(rows):
    if len(rows) < 2 or float(rows[1]["value"]) == 0: return None
    qoq = float(rows[0]["value"]) / float(rows[1]["value"]) - 1
    return ((1 + qoq) ** 4 - 1) * 100

@app.post("/data/analyze/fred", dependencies=[Depends(require_admin)])
def analyze_fred():
    """Create a provisional USD fundamentals score from stored FRED observations."""
    with db() as conn:
        series = {name: _get_macro_series(conn, name) for name in (
            "nonfarm_payrolls", "unemployment_rate", "real_gdp",
            "retail_sales", "industrial_production")}
        signals = {}
        details = []

        payroll_yoy = _yoy_change(series["nonfarm_payrolls"])
        if payroll_yoy is not None:
            signals["nonfarm_payrolls"] = _growth_signal(payroll_yoy)
            details.append(f"Nonfarm payrolls: {payroll_yoy:.2f}% year over year; signal {signals['nonfarm_payrolls']:+.1f}.")

        unemployment = series["unemployment_rate"]
        if len(unemployment) >= 2:
            latest_u = float(unemployment[0]["value"])
            latest_date = datetime.strptime(unemployment[0]["observation_date"], "%Y-%m-%d").date()
            target = latest_date.replace(year=latest_date.year - 1)
            prior_u = next((float(r["value"]) for r in unemployment[1:]
                            if datetime.strptime(r["observation_date"], "%Y-%m-%d").date() <= target), None)
            if prior_u is not None:
                delta = latest_u - prior_u
                signal = 2.0 if delta <= -0.5 else 1.0 if delta <= -0.2 else -2.0 if delta >= 0.5 else -1.0 if delta >= 0.2 else 0.0
                signals["unemployment_rate"] = signal
                details.append(f"Unemployment: {latest_u:.2f}% versus {prior_u:.2f}% one year earlier; signal {signal:+.1f}.")

        gdp_growth = _gdp_qoq_annualized(series["real_gdp"])
        if gdp_growth is not None:
            signal = 3.0 if gdp_growth >= 3 else 2.0 if gdp_growth >= 1.5 else 1.0 if gdp_growth >= 0.5 else -3.0 if gdp_growth <= -2 else -2.0 if gdp_growth <= -1 else -1.0 if gdp_growth <= -0.5 else 0.0
            signals["real_gdp"] = signal
            details.append(f"Real GDP: latest quarter annualized growth estimate {gdp_growth:.2f}%; signal {signal:+.1f}.")

        for indicator, label in (("retail_sales", "Retail sales"), ("industrial_production", "Industrial production")):
            change = _yoy_change(series[indicator])
            if change is not None:
                signals[indicator] = _growth_signal(change)
                details.append(f"{label}: {change:.2f}% year over year; signal {signals[indicator]:+.1f}.")

        if not signals:
            raise HTTPException(409, "Not enough stored observations to calculate a fundamentals score. Run FRED ingestion first.")

        fundamentals = round(sum(signals.values()) / len(signals), 2)
        row = conn.execute(text("SELECT pillars FROM scores WHERE currency='USD'")).mappings().first()
        pillars = json.loads(row["pillars"]) if row else {k: 0 for k in PILLARS}
        previous = weighted(pillars)
        pillars["fundamentals"] = fundamentals
        explanation = ("Provisional FRED-based USD fundamentals assessment. " +
                       "Only growth and labour-market indicators are scored; inflation, Fed policy, yields, expectations and risk are not automatically inferred. " +
                       "Signals: " + " ".join(details))
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='USD'"""),
            {"pillars": json.dumps(pillars), "previous": previous, "updated": now, "explanation": explanation})

    current = weighted(pillars)
    return {"currency": "USD", "fundamentals_score": fundamentals,
            "previous_total_score": previous, "new_total_score": current,
            "stance": stance(current), "signals": signals,
            "indicators_used": list(signals), "explanation": explanation,
            "warning": "Provisional rules-based analysis, not a complete macro forecast or trading signal."}


def _inflation_level_signal(rate):
    """Policy-pressure signal versus the Fed's 2% longer-run inflation objective."""
    if rate >= 4.0: return 3.0
    if rate >= 3.0: return 2.0
    if rate >= 2.5: return 1.0
    if rate >= 1.5: return 0.0
    if rate > 0.0: return -1.0
    return -3.0

def _annualized_three_month_change(rows, start_index=0):
    """Annualized change across a three-month span in a monthly price index."""
    if len(rows) <= start_index + 3:
        return None
    earlier = float(rows[start_index + 3]["value"])
    latest = float(rows[start_index]["value"])
    if earlier <= 0:
        return None
    return ((latest / earlier) ** 4 - 1) * 100

@app.post("/data/analyze/fred/inflation", dependencies=[Depends(require_admin)])
def analyze_fred_inflation():
    """Score USD inflation pressure and momentum from FRED headline and core CPI."""
    with db() as conn:
        headline = _get_macro_series(conn, "consumer_price_index", limit=30)
        core = _get_macro_series(conn, "core_cpi", limit=30)

        headline_yoy = _yoy_change(headline)
        core_yoy = _yoy_change(core)
        if headline_yoy is None and core_yoy is None:
            raise HTTPException(409, "Not enough headline or core CPI observations. Run POST /data/ingest/fred first.")

        signals = {}
        details = []
        if headline_yoy is not None:
            signals["headline_cpi"] = _inflation_level_signal(headline_yoy)
            details.append(f"Headline CPI: {headline_yoy:.2f}% year over year; policy-pressure signal {signals['headline_cpi']:+.1f}.")
        if core_yoy is not None:
            signals["core_cpi"] = _inflation_level_signal(core_yoy)
            details.append(f"Core CPI: {core_yoy:.2f}% year over year; policy-pressure signal {signals['core_cpi']:+.1f}.")

        momentum_values = []
        for label, rows in (("headline", headline), ("core", core)):
            recent = _annualized_three_month_change(rows, 0)
            prior = _annualized_three_month_change(rows, 3)
            if recent is not None and prior is not None:
                delta = recent - prior
                signal = 1.0 if delta >= 0.5 else -1.0 if delta <= -0.5 else 0.0
                momentum_values.append(signal)
                details.append(f"{label.title()} CPI momentum: latest 3-month annualized pace {recent:.2f}% versus {prior:.2f}% in the preceding 3-month period; momentum signal {signal:+.1f}.")
        if momentum_values:
            signals["inflation_momentum"] = round(sum(momentum_values) / len(momentum_values), 2)

        inflation_score = round(sum(signals.values()) / len(signals), 2)
        row = conn.execute(text("SELECT pillars FROM scores WHERE currency='USD'")).mappings().first()
        pillars = json.loads(row["pillars"]) if row else {k: 0 for k in PILLARS}
        previous = weighted(pillars)
        pillars["inflation"] = inflation_score
        explanation = (
            "Provisional FRED-based USD inflation assessment. Positive scores indicate stronger inflation pressure that may keep Fed policy restrictive; negative scores indicate below-target pressure that may allow easing. This is a policy-pressure measure, not a claim that higher inflation is inherently good for the currency. "
            "The model compares headline/core CPI with the Fed's 2% longer-run objective and checks recent momentum. "
            + " ".join(details)
        )
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='USD'"""),
            {"pillars": json.dumps(pillars), "previous": previous, "updated": now, "explanation": explanation})

    current = weighted(pillars)
    return {
        "currency": "USD",
        "inflation_score": inflation_score,
        "previous_total_score": previous,
        "new_total_score": current,
        "stance": stance(current),
        "signals": signals,
        "indicators_used": [x for x, rows in (("consumer_price_index", headline), ("core_cpi", core)) if rows],
        "explanation": explanation,
        "warning": "Provisional rules-based inflation policy-pressure assessment. It does not replace Fed forecasts, inflation expectations, market pricing or real-yield analysis."
    }


def _yield_change_signal(change_pp):
    """Directional signal from a three-month change in yield, in percentage points."""
    if change_pp >= 0.50: return 3.0
    if change_pp >= 0.25: return 2.0
    if change_pp >= 0.10: return 1.0
    if change_pp <= -0.50: return -3.0
    if change_pp <= -0.25: return -2.0
    if change_pp <= -0.10: return -1.0
    return 0.0

def _three_month_yield_change(rows):
    """Compare the latest daily yield with the closest observation at least 90 days earlier."""
    if len(rows) < 2:
        return None
    latest_date = datetime.strptime(rows[0]["observation_date"], "%Y-%m-%d").date()
    target = latest_date - timedelta(days=90)
    prior = next((r for r in rows[1:]
                  if datetime.strptime(r["observation_date"], "%Y-%m-%d").date() <= target), None)
    if prior is None:
        return None
    return float(rows[0]["value"]) - float(prior["value"])


GLOBAL_YIELD_PROXIES = {
    "EUR": "German 10-year Bund benchmark proxy",
    "GBP": "UK 10-year government bond",
    "CAD": "Canada 10-year government bond",
    "CHF": "Swiss 10-year government bond",
    "AUD": "Australia 10-year government bond",
    "JPY": "Japan 10-year government bond",
    "NZD": "New Zealand 10-year government bond",
}


@app.post("/data/analyze/global-yields", dependencies=[Depends(require_admin)])
def analyze_global_yields():
    """Score non-USD 10-year yield momentum relative to the US using monthly OECD/FRED data."""
    marker = "OECD/FRED 10-year yield momentum:"
    with db() as conn:
        def yield_rows(currency):
            return conn.execute(text("""SELECT observation_date,value FROM macro_observations
                WHERE currency=:currency AND indicator='government_bond_yield_10y' AND source='FRED'
                ORDER BY observation_date DESC LIMIT 18"""), {"currency": currency}).mappings().all()

        usd_rows = yield_rows("USD")
        usd_change = _three_month_yield_change(usd_rows)
        if usd_change is None:
            return {"status": "insufficient_data", "updated_currencies": 0,
                    "reason": "Not enough monthly US 10-year yield observations."}
        results = []
        for currency, label in GLOBAL_YIELD_PROXIES.items():
            rows = yield_rows(currency)
            currency_change = _three_month_yield_change(rows)
            if currency_change is None:
                results.append({"currency": currency, "status": "insufficient_data"})
                continue
            relative_change = currency_change - usd_change
            signal = _yield_change_signal(relative_change)
            score_row = conn.execute(text("SELECT pillars,explanation FROM scores WHERE currency=:currency"),
                                     {"currency": currency}).mappings().first()
            if not score_row:
                results.append({"currency": currency, "status": "score_missing"})
                continue
            pillars = json.loads(score_row["pillars"]) if score_row["pillars"] else {k: 0 for k in PILLARS}
            previous = weighted(pillars)
            pillars["yields"] = signal
            existing = (score_row["explanation"] or "").split(marker)[0].strip()
            note = (f"{marker} {label} changed {currency_change:+.2f} percentage points over "
                    f"approximately three months versus US 10-year yields ({usd_change:+.2f} pp); "
                    f"relative momentum {relative_change:+.2f} pp, directional signal {signal:+.1f}.")
            explanation = (existing + " " + note).strip()
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
                updated_at=:updated,explanation=:explanation WHERE currency=:currency"""), {
                "pillars": json.dumps(pillars), "previous": previous, "updated": now,
                "explanation": explanation, "currency": currency})
            results.append({"currency": currency, "status": "updated",
                            "yield_change_3m_pp": round(currency_change, 3),
                            "us_yield_change_3m_pp": round(usd_change, 3),
                            "relative_change_3m_pp": round(relative_change, 3),
                            "yields_score": signal, "new_total_score": weighted(pillars),
                            "proxy": label})
    updated = sum(1 for r in results if r["status"] == "updated")
    return {"status": "updated" if updated == len(GLOBAL_YIELD_PROXIES) else "partial",
            "updated_currencies": updated, "us_yield_change_3m_pp": round(usd_change, 3),
            "method": "Three-month change in each currency's monthly OECD 10-year sovereign yield minus the US 10-year yield change. This is a long-end momentum proxy, not a 2-year policy-expectations spread.",
            "results": results}

@app.post("/data/analyze/fred/yields", dependencies=[Depends(require_admin)])
def analyze_fred_yields():
    """Score USD nominal and real yield direction using stored daily FRED observations."""
    with db() as conn:
        series = {
            "2y_nominal": _get_macro_series(conn, "treasury_2y_yield", limit=150),
            "10y_real": _get_macro_series(conn, "real_10y_treasury_yield", limit=150),
            "10y_nominal": _get_macro_series(conn, "treasury_10y_yield", limit=150),
        }
        signals = {}
        details = []
        for key, rows in series.items():
            change = _three_month_yield_change(rows)
            if change is None:
                continue
            signal = _yield_change_signal(change)
            signals[key] = signal
            details.append(
                f"{key.replace('_', ' ')} changed by {change:+.2f} percentage points over approximately three months; directional signal {signal:+.1f}."
            )
        if not signals:
            raise HTTPException(409, "Not enough daily Treasury yield observations. Run POST /data/ingest/fred after deploying this update.")

        yields_score = round(sum(signals.values()) / len(signals), 2)
        row = conn.execute(text("SELECT pillars FROM scores WHERE currency='USD'")).mappings().first()
        pillars = json.loads(row["pillars"]) if row else {k: 0 for k in PILLARS}
        previous = weighted(pillars)
        pillars["yields"] = yields_score
        explanation = (
            "Provisional FRED-based USD yields assessment. Rising nominal yields can support USD through higher relative returns, while rising real yields can strengthen that channel; falling yields can weaken it. "
            "This model measures the direction of US yields, not the US-versus-foreign yield differential, and does not account for whether moves reflect growth, inflation risk or term premium. "
            + " ".join(details)
        )
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
            updated_at=:updated,explanation=:explanation WHERE currency='USD'"""),
            {"pillars": json.dumps(pillars), "previous": previous, "updated": now,
             "explanation": explanation})
    current = weighted(pillars)
    return {
        "currency": "USD",
        "yields_score": yields_score,
        "previous_total_score": previous,
        "new_total_score": current,
        "stance": stance(current),
        "signals": signals,
        "indicators_used": [name for name, rows in series.items() if rows],
        "explanation": explanation,
        "warning": "Provisional directional yield assessment, not a cross-country yield-spread model or trading signal."
    }


def _three_month_percent_change(rows):
    """Return percentage change versus the closest observation at least 90 days earlier."""
    if len(rows) < 2:
        return None
    latest = float(rows[0]["value"])
    if latest == 0:
        return None
    latest_date = datetime.strptime(rows[0]["observation_date"], "%Y-%m-%d").date()
    target = latest_date - timedelta(days=90)
    prior = next((r for r in rows[1:]
                  if datetime.strptime(r["observation_date"], "%Y-%m-%d").date() <= target), None)
    if prior is None or float(prior["value"]) == 0:
        return None
    return (latest / float(prior["value"]) - 1) * 100


def _vix_risk_signal(change):
    """Positive means rising fear / risk-off; negative means easing fear / risk-on."""
    if change >= 5: return 3.0
    if change >= 2: return 2.0
    if change >= 1: return 1.0
    if change <= -5: return -3.0
    if change <= -2: return -2.0
    if change <= -1: return -1.0
    return 0.0


def _equity_risk_signal(return_pct):
    """Invert equity direction: falling equities imply risk-off and potential USD haven demand."""
    if return_pct <= -10: return 3.0
    if return_pct <= -5: return 2.0
    if return_pct <= -2: return 1.0
    if return_pct >= 10: return -3.0
    if return_pct >= 5: return -2.0
    if return_pct >= 2: return -1.0
    return 0.0


def _financial_conditions_signal(change):
    """A rising NFCI indicates tightening financial conditions."""
    if change >= 0.20: return 2.0
    if change >= 0.10: return 1.0
    if change <= -0.20: return -2.0
    if change <= -0.10: return -1.0
    return 0.0


# Provisional currency sensitivities to a common global risk-off regime.
# Positive beta = tends to benefit from risk-off; negative beta = tends to suffer.
# These are explicit starting assumptions, not measured/live FX betas; calibrate later.
RISK_SENSITIVITY = {
    "USD": 1.00, "EUR": -0.25, "GBP": -0.25, "CHF": 0.75,
    "JPY": 0.75, "CAD": -0.40, "AUD": -0.75, "NZD": -0.75,
}


@app.post("/data/analyze/fred/risk", dependencies=[Depends(require_admin)])
def analyze_fred_risk():
    """Apply a shared FRED risk regime through explicit currency sensitivity assumptions."""
    with db() as conn:
        vix = _get_macro_series(conn, "vix", limit=180)
        equities = _get_macro_series(conn, "sp500_index", limit=180)
        nfci = _get_macro_series(conn, "national_financial_conditions_index", limit=40)
        oil = _get_macro_series(conn, "wti_crude_oil", limit=180)
        signals = {}
        details = []
        if len(vix) >= 2:
            latest_vix = float(vix[0]["value"])
            vix_change = _three_month_yield_change(vix)
            if vix_change is not None:
                signals["vix_risk_off"] = _vix_risk_signal(vix_change)
                details.append(f"VIX is {latest_vix:.2f} and changed by {vix_change:+.2f} index points over approximately three months; risk-off signal {signals['vix_risk_off']:+.1f}.")
        if len(equities) >= 2:
            equity_return = _three_month_percent_change(equities)
            if equity_return is not None:
                signals["sp500_risk_off"] = _equity_risk_signal(equity_return)
                details.append(f"S&P 500 changed by {equity_return:+.2f}% over approximately three months; risk-off signal {signals['sp500_risk_off']:+.1f}.")
        if len(nfci) >= 2:
            nfci_change = _three_month_yield_change(nfci)
            if nfci_change is not None:
                signals["financial_conditions"] = _financial_conditions_signal(nfci_change)
                details.append(f"Chicago Fed NFCI changed by {nfci_change:+.3f} over approximately three months; tightening/easing signal {signals['financial_conditions']:+.1f}.")
        if not signals:
            raise HTTPException(409, "Not enough VIX, S&P 500 or NFCI observations. Run POST /data/ingest/fred with VIXCLS, SP500 and NFCI.")
        global_risk_off = round(sum(signals.values()) / len(signals), 2)
        oil_context = None
        if oil:
            oil_context = {"latest_usd_per_barrel": round(float(oil[0]["value"]), 2),
                           "observation_date": oil[0]["observation_date"]}
        updates = []
        for currency in CURRENCIES:
            sensitivity = RISK_SENSITIVITY[currency]
            currency_risk = round(max(-5.0, min(5.0, global_risk_off * sensitivity)), 2)
            row = conn.execute(text("SELECT pillars FROM scores WHERE currency=:currency"),
                               {"currency": currency}).mappings().first()
            pillars = json.loads(row["pillars"]) if row else {k: 0 for k in PILLARS}
            previous = weighted(pillars)
            pillars["risk"] = currency_risk
            explanation = (
                f"Provisional currency-specific risk overlay. Common risk-off regime score {global_risk_off:+.2f}/5 "
                f"was multiplied by the {currency} sensitivity assumption {sensitivity:+.2f}, producing a risk pillar "
                f"of {currency_risk:+.2f}/5. Positive sensitivity means the currency is modelled as benefiting from "
                f"risk-off conditions; negative sensitivity means it is modelled as risk-sensitive. "
                "Sensitivity values are transparent starting assumptions, not statistically estimated FX betas. "
                "The model currently uses US VIX, S&P 500 and Chicago Fed NFCI proxies; it does not yet include "
                "regional equity, credit, volatility, commodity-beta or FX-flow confirmation. "
                + " ".join(details)
            )
            if currency == "CAD" and oil_context:
                explanation += (
                    f" WTI context is USD {oil_context['latest_usd_per_barrel']:.2f} per barrel "
                    f"({oil_context['observation_date']}); oil is not yet scored into CAD risk."
                )
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
                updated_at=:updated,explanation=:explanation WHERE currency=:currency"""),
                {"pillars": json.dumps(pillars), "previous": previous, "updated": now,
                 "explanation": explanation, "currency": currency})
            current = weighted(pillars)
            updates.append({"currency": currency, "risk_sensitivity_assumption": sensitivity,
                "risk_score": currency_risk, "previous_total_score": previous,
                "new_total_score": current, "stance": stance(current), "explanation": explanation})
    return {"global_risk_off_regime": global_risk_off, "signals": signals,
        "currency_updates": updates, "oil_context": oil_context,
        "method": "Common US risk-regime proxy multiplied by explicit currency sensitivity assumptions.",
        "warning": "Provisional sensitivity overlay only. Betas are not statistically calibrated and regional/global cross-asset confirmation is not yet connected."}


def _data_status_summary(conn):
    """Describe actual provider observations and manual assessments without overstating coverage."""
    source_rows = conn.execute(text("""SELECT currency,source,COUNT(*) AS observations,
        MAX(observation_date) AS latest_observation
        FROM macro_observations GROUP BY currency,source ORDER BY currency,source""")).mappings().all()
    by_currency = {cur: [] for cur in CURRENCIES}
    providers = {}
    for row in source_rows:
        by_currency[row["currency"]].append({"provider": row["source"],
            "observations": int(row["observations"]), "latest_observation": row["latest_observation"]})
        providers[row["source"]] = providers.get(row["source"], 0) + int(row["observations"])
    central_rows = conn.execute(text("""SELECT currency,MAX(assessed_at) AS latest_assessment
        FROM central_bank_assessments GROUP BY currency""")).mappings().all()
    central = {row["currency"]: row["latest_assessment"] for row in central_rows}
    currencies = {cur: {"observation_sources": by_currency[cur],
        "central_bank_assessment": "manual" if cur in central else "not_recorded",
        "central_bank_assessed_at": central.get(cur)} for cur in CURRENCIES}
    return {"coverage": "partial_provider_data" if source_rows else "manual_only",
        "providers": providers, "fred_configured": bool(os.getenv("FRED_API_KEY")),
        "currencies": currencies,
        "limitations": "FRED observations currently cover US macro and risk proxies; World Bank observations are annual baselines; central-bank assessments are manually submitted. A configured provider key does not mean every currency or pillar has a live feed."}


@app.get("/data/status")
def data_status():
    """Return source-level observation freshness using frequency-aware age limits."""
    today = datetime.now(timezone.utc).date()
    # Monthly/quarterly dates mark the start of the reporting period, not publication day.
    # Allow a practical release lag before flagging an observation as stale.
    limits = {"Daily": 7, "Weekly": 18, "Monthly": 95, "Quarterly": 190, "Annual": 550}
    with db() as conn:
        rows = conn.execute(text("""SELECT currency,indicator,source,frequency,
            COUNT(*) AS observations,MAX(observation_date) AS latest_observation,
            MAX(fetched_at) AS last_fetched
            FROM macro_observations GROUP BY currency,indicator,source,frequency
            ORDER BY currency,source,indicator""")).mappings().all()
        summary = _data_status_summary(conn)
    items = []
    for row in rows:
        latest = datetime.strptime(row["latest_observation"], "%Y-%m-%d").date()
        frequency = row["frequency"] or "Unknown"
        # Annual observations are stored as YYYY-01-01 to identify the reporting year.
        # Measure their age from the end of that year, not from January 1.
        freshness_date = (latest.replace(month=12, day=31)
                          if frequency == "Annual" else latest)
        age = max(0, (today - freshness_date).days)
        limit = limits.get(frequency)
        state = "current" if limit is not None and age <= limit else "stale"
        items.append({"currency": row["currency"], "indicator": row["indicator"],
            "provider": row["source"], "frequency": frequency,
            "observations": int(row["observations"]), "latest_observation": row["latest_observation"],
            "last_fetched": row["last_fetched"], "age_days": age, "status": state,
            "freshness_limit_days": limit})
    return {"checked_at": datetime.now(timezone.utc).isoformat(),
        "sources": items, "source_count": len(items),
        "current_count": sum(1 for x in items if x["status"] == "current"),
        "stale_count": sum(1 for x in items if x["status"] == "stale"),
        "coverage": summary["coverage"], "provider_totals": summary["providers"],
        "limitations": "Freshness is measured against the observation period, not the fetch time. Annual observations stored on January 1 are aged from December 31 of that reporting year. Monthly and quarterly windows include normal publication lag from the start of the reporting period. Thresholds vary by frequency; missing providers are not evidence of a current release."}


@app.post("/scores/snapshot", dependencies=[Depends(require_admin)])
def save_score_snapshot():
    """Save one daily historical score per currency; repeated runs replace that day's row."""
    now = datetime.now(timezone.utc)
    snapshot_date = now.date().isoformat()
    saved = 0
    with db() as conn:
        rows = conn.execute(text("SELECT currency,pillars FROM scores ORDER BY currency")).mappings().all()
        for row in rows:
            pillars = json.loads(row["pillars"])
            conn.execute(text("""INSERT INTO score_snapshots
                (snapshot_date,currency,score,stance,pillars,created_at)
                VALUES(:date,:currency,:score,:stance,:pillars,:created)
                ON CONFLICT(snapshot_date,currency) DO UPDATE SET
                score=:score,stance=:stance,pillars=:pillars,created_at=:created"""), {
                "date": snapshot_date, "currency": row["currency"],
                "score": weighted(pillars), "stance": stance(weighted(pillars)),
                "pillars": json.dumps(pillars), "created": now.isoformat()})
            saved += 1
    return {"saved": saved, "snapshot_date": snapshot_date, "status": "ok"}


@app.get("/scores/history")
def get_score_history(currency: str | None = None, days: int = 30):
    days = max(1, min(365, days))
    params = {"limit": days * (1 if currency else len(CURRENCIES))}
    clause = ""
    if currency:
        cur = currency.upper()
        if cur not in CURRENCIES:
            raise HTTPException(400, "Unsupported currency")
        clause = "WHERE currency=:currency"
        params["currency"] = cur
    with db() as conn:
        rows = conn.execute(text("SELECT * FROM score_snapshots " + clause +
            " ORDER BY snapshot_date DESC,currency LIMIT :limit"), params).mappings().all()
    return {"history": [dict(r) for r in rows], "count": len(rows), "days_requested": days,
        "note": "Historical records begin when the automated daily snapshot job first runs; no earlier history is fabricated."}


@app.get("/health")
def health():
    with db() as conn:
        status = _data_status_summary(conn)
    return {"status": "ok", "service": "Marco IQ Engine", "database": engine.dialect.name,
        "live_data_connected": status["coverage"] == "partial_provider_data",
        "data_coverage": status["coverage"], "fred_provider_configured": bool(os.getenv("FRED_API_KEY"))}


@app.get("/scores")
def get_scores():
    with db() as conn:
        rows = conn.execute(text("SELECT * FROM scores ORDER BY currency")).mappings().all()
        data_status = _data_status_summary(conn)
    out = []
    for r in rows:
        p = json.loads(r["pillars"])
        out.append({"currency": r["currency"], "pillars": p, "score": weighted(p),
            "previous_score": r["previous_score"], "stance": stance(weighted(p)),
            "updated_at": r["updated_at"], "explanation": r["explanation"]})
    return {"scores": out, "weights": PILLARS, "data_status": data_status}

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

# Standard 28 major and cross-FX pairs. Each pair appears once in conventional market notation.
STANDARD_PAIRS = [
    "EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDJPY", "USDCAD", "USDCHF",
    "EURGBP", "EURJPY", "EURCHF", "EURCAD", "EURAUD", "EURNZD",
    "GBPJPY", "GBPCHF", "GBPCAD", "GBPAUD", "GBPNZD",
    "CHFJPY", "CADJPY", "AUDJPY", "NZDJPY",
    "CADCHF", "AUDCHF", "NZDCHF",
    "AUDCAD", "NZDCAD", "AUDNZD",
]

# Pair-relative strength bands, applied to the base-minus-quote score.
PAIR_STRENGTH_THRESHOLDS = {"mild": 0.25, "moderate": 1.0, "strong": 2.0}

def pair_strength(score):
    magnitude = abs(score)
    if magnitude < PAIR_STRENGTH_THRESHOLDS["mild"]:
        return "neutral"
    if magnitude >= PAIR_STRENGTH_THRESHOLDS["strong"]:
        level = "strong"
    elif magnitude >= PAIR_STRENGTH_THRESHOLDS["moderate"]:
        level = "moderate"
    else:
        level = "mild"
    direction = "bullish" if score > 0 else "bearish"
    return f"{level} {direction}"

@app.get("/pairs")
def pairs():
    with db() as conn:
        rows = conn.execute(text("SELECT currency,pillars FROM scores")).mappings().all()
    vals = {r["currency"]: weighted(json.loads(r["pillars"])) for r in rows}
    result = []
    for pair in STANDARD_PAIRS:
        base, quote = pair[:3], pair[3:]
        s = round(vals[base] - vals[quote], 3)
        result.append({
            "pair": pair,
            "base_score": vals[base],
            "quote_score": vals[quote],
            "relative_score": s,
            "outlook": pair_strength(s),
            "strength": pair_strength(s),
        })
    return {
        "pairs": result,
        "pair_count": len(result),
        "strength_thresholds": PAIR_STRENGTH_THRESHOLDS,
        "calculation": "base currency score minus quote currency score",
    }


# International baseline data: World Bank World Development Indicators.
# These are annual structural indicators, not high-frequency release data.
WORLD_BANK_COUNTRIES = {
    "EUR": ("EUU", "Euro area"),
    "GBP": ("GBR", "United Kingdom"),
    "CHF": ("CHE", "Switzerland"),
    "JPY": ("JPN", "Japan"),
    "CAD": ("CAN", "Canada"),
    "AUD": ("AUS", "Australia"),
    "NZD": ("NZL", "New Zealand"),
}
WORLD_BANK_INDICATORS = {
    "gdp_growth": ("NY.GDP.MKTP.KD.ZG", "GDP growth (annual %)"),
    "inflation": ("FP.CPI.TOTL.ZG", "Consumer price inflation (annual %)"),
    "unemployment_rate": ("SL.UEM.TOTL.ZS", "Unemployment (% of labour force)"),
}

@app.get("/data/worldbank/catalog")
def worldbank_catalog():
    return {
        "provider": "World Bank World Development Indicators",
        "authentication_required": False,
        "frequency": "Annual",
        "currencies": [
            {"currency": cur, "economy_code": code, "economy": name}
            for cur, (code, name) in WORLD_BANK_COUNTRIES.items()
        ],
        "indicators": [
            {"indicator": key, "series_id": value[0], "description": value[1]}
            for key, value in WORLD_BANK_INDICATORS.items()
        ],
        "limitations": "Annual data is delayed and is a structural baseline, not a substitute for monthly or quarterly national releases."
    }

@app.post("/data/ingest/worldbank", dependencies=[Depends(require_admin)])
def ingest_worldbank(start_year: int = 2015, currency: str | None = None):
    """Import annual international macro baseline data, one economy per request when requested."""
    if start_year < 1960 or start_year > datetime.now(timezone.utc).year:
        raise HTTPException(400, "start_year must be between 1960 and the current year")
    end_year = datetime.now(timezone.utc).year
    selected = WORLD_BANK_COUNTRIES
    if currency:
        currency = currency.upper()
        if currency not in WORLD_BANK_COUNTRIES:
            raise HTTPException(400, "Unsupported currency. Choose EUR, GBP, CHF, JPY, CAD, AUD or NZD.")
        selected = {currency: WORLD_BANK_COUNTRIES[currency]}

    saved = 0
    fetched_at = datetime.now(timezone.utc).isoformat()
    results = []
    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=15.0), headers={"User-Agent": "MarcoIQ/1.0"}) as client:
            for cur, (country_code, country_name) in selected.items():
                counts = {key: 0 for key in WORLD_BANK_INDICATORS}
                with db() as conn:
                    for indicator, (series_id, label) in WORLD_BANK_INDICATORS.items():
                        url = f"https://api.worldbank.org/v2/country/{country_code}/indicator/{series_id}"
                        response = client.get(url, params={
                            "format": "json", "date": f"{start_year}:{end_year}", "per_page": 1000
                        })
                        response.raise_for_status()
                        payload = response.json()
                        if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
                            raise HTTPException(502, f"World Bank returned an unexpected response for {cur} {indicator}")
                        for obs in payload[1]:
                            raw = obs.get("value")
                            year = obs.get("date")
                            if raw is None or not year:
                                continue
                            try:
                                value = float(raw)
                                observation_date = f"{int(year):04d}-01-01"
                            except (TypeError, ValueError):
                                continue
                            conn.execute(text("""INSERT INTO macro_observations
                                (currency,indicator,observation_date,value,units,frequency,source,source_url,fetched_at)
                                VALUES(:currency,:indicator,:date,:value,:units,:frequency,:source,:url,:fetched)
                                ON CONFLICT(currency,indicator,observation_date,source) DO UPDATE SET
                                value=:value,units=:units,frequency=:frequency,source_url=:url,fetched_at=:fetched"""), {
                                "currency": cur, "indicator": indicator, "date": observation_date,
                                "value": value, "units": label, "frequency": "Annual",
                                "source": "World Bank WDI", "url": url, "fetched": fetched_at
                            })
                            counts[indicator] += 1
                currency_saved = sum(counts.values())
                saved += currency_saved
                results.append({"currency": cur, "economy": country_name, "saved": currency_saved,
                                "indicators": counts, "status": "ok" if currency_saved else "no_data"})
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, "World Bank rejected a data request: " + str(exc.response.status_code))
    except httpx.HTTPError as exc:
        raise HTTPException(502, "World Bank data request failed: " + str(exc))
    except ValueError as exc:
        raise HTTPException(502, "World Bank returned an invalid response: " + str(exc))
    return {"provider": "World Bank WDI", "saved_or_updated": saved,
            "start_year": start_year, "end_year": end_year, "results": results,
            "warning": "Annual observations are delayed and should be combined with timely national releases before making trading decisions.",
            "tip": "Use the currency query parameter to import one economy per request if a full import times out."}

@app.post("/data/analyze/worldbank", dependencies=[Depends(require_admin)])
def analyze_worldbank():
    """Update provisional non-USD fundamentals scores using annual World Bank data."""
    updated = []
    with db() as conn:
        for currency, (country_code, country_name) in WORLD_BANK_COUNTRIES.items():
            rows = {}
            for indicator in ("gdp_growth", "inflation", "unemployment_rate"):
                rows[indicator] = conn.execute(text("""SELECT observation_date,value FROM macro_observations
                    WHERE currency=:currency AND indicator=:indicator AND source='World Bank WDI'
                    ORDER BY observation_date DESC LIMIT 5"""),
                    {"currency": currency, "indicator": indicator}).mappings().all()

            signals = {}
            details = []
            if rows["gdp_growth"]:
                latest_gdp = float(rows["gdp_growth"][0]["value"])
                signals["gdp_growth"] = _growth_signal(latest_gdp)
                details.append(f"GDP growth was {latest_gdp:.2f}% in {rows['gdp_growth'][0]['observation_date'][:4]}; signal {signals['gdp_growth']:+.1f}.")
            if len(rows["unemployment_rate"]) >= 2:
                latest_u = float(rows["unemployment_rate"][0]["value"])
                prior_u = float(rows["unemployment_rate"][1]["value"])
                delta_u = latest_u - prior_u
                signal_u = 2.0 if delta_u <= -0.5 else 1.0 if delta_u <= -0.2 else -2.0 if delta_u >= 0.5 else -1.0 if delta_u >= 0.2 else 0.0
                signals["unemployment_rate"] = signal_u
                details.append(f"Unemployment was {latest_u:.2f}% versus {prior_u:.2f}% in the previous available observation; signal {signal_u:+.1f}.")

            inflation_rows = rows["inflation"]
            inflation_latest = None
            if inflation_rows:
                inflation_latest = {
                    "year": inflation_rows[0]["observation_date"][:4],
                    "rate": round(float(inflation_rows[0]["value"]), 3)
                }
                details.append(f"Annual CPI inflation was {inflation_latest['rate']:.2f}% in {inflation_latest['year']}; displayed for context but not scored until country-specific inflation targets and policy context are integrated.")

            if not signals:
                updated.append({"currency": currency, "economy": country_name,
                                "status": "insufficient_data", "signals": {}})
                continue

            fundamentals = round(sum(signals.values()) / len(signals), 2)
            score_row = conn.execute(text("SELECT pillars FROM scores WHERE currency=:currency"),
                                      {"currency": currency}).mappings().first()
            pillars = json.loads(score_row["pillars"]) if score_row else {k: 0 for k in PILLARS}
            previous = weighted(pillars)
            pillars["fundamentals"] = fundamentals
            explanation = ("Provisional World Bank annual fundamentals baseline. " +
                "Only annual GDP growth and the change in unemployment are scored. Inflation is shown but not scored; central-bank policy, yields, monthly releases, revisions and market expectations are not yet integrated. " +
                "Signals: " + " ".join(details))
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
                updated_at=:updated,explanation=:explanation WHERE currency=:currency"""),
                {"pillars": json.dumps(pillars), "previous": previous, "updated": now,
                 "explanation": explanation, "currency": currency})
            updated.append({
                "currency": currency, "economy": country_name, "status": "updated",
                "fundamentals_score": fundamentals, "previous_total_score": previous,
                "new_total_score": weighted(pillars), "stance": stance(weighted(pillars)),
                "signals": signals, "inflation_context": inflation_latest,
                "explanation": explanation
            })
    return {"provider": "World Bank WDI", "currencies": updated,
            "warning": "These are provisional annual fundamentals baselines, not complete macro scores or trading signals."}
