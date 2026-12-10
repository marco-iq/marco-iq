from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text

CATEGORIES = (
    "policy_decision", "meeting_minutes", "economic_projections",
    "monetary_policy_report", "central_bank_speech", "financial_stability",
    "research_or_statistics", "administrative_or_routine", "other"
)

def _published_date(value):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None

def classify_announcement(item):
    title = item.get("title") or ""
    summary = item.get("summary") or ""
    content = (title + " " + summary).lower()
    reasons = []

    patterns = [
        ("policy_decision", r"\b(rate decision|interest rate decision|policy rate|cash rate|official cash rate|ocr held|ocr lowered|ocr raised|rate held|rates held|rate cut|rate hike|rate increase|rate decreased|rate reduced|monetary policy decision|fomc statement|monetary policy statement)\b"),
        ("meeting_minutes", r"\b(minutes of|meeting minutes|minutes from|record of meeting|monetary policy committee minutes|fomc minutes)\b"),
        ("economic_projections", r"\b(economic projections|summary of economic projections|staff projections|inflation forecast|growth forecast|outlook projections)\b"),
        ("monetary_policy_report", r"\b(monetary policy report|monetary policy review|inflation report|statement on monetary policy)\b"),
        ("central_bank_speech", r"\b(speech|remarks|address|governor .* said|governor .* speaks|testimony)\b"),
        ("financial_stability", r"\b(financial stability|systemic risk|financial policy committee|banking stability|macroprudential)\b"),
        ("research_or_statistics", r"\b(statistics|statistical release|data release|research paper|analytical note|working paper|survey|indicators for|government bonds held)\b"),
        ("administrative_or_routine", r"\b(appointment|procurement|tender|consultation|recruitment|annual accounts|annual report|website update|restructure|organizational change)\b"),
    ]
    category = "other"
    for candidate, pattern in patterns:
        if re.search(pattern, content, re.I):
            category = candidate
            reasons.append("Matched publication-type keywords: " + candidate.replace("_", " "))
            break

    high_categories = {"policy_decision", "meeting_minutes", "economic_projections", "monetary_policy_report"}
    medium_categories = {"central_bank_speech", "financial_stability"}
    if category in high_categories:
        relevance = "high"
    elif category in medium_categories:
        relevance = "medium"
    elif category in {"research_or_statistics"}:
        relevance = "low"
    else:
        relevance = "low"

    tone = "unclear"
    if re.search(r"\b(hawkish|more restrictive|further tightening|additional tightening|raise rates|higher for longer)\b", content):
        tone = "hawkish"
        reasons.append("Explicit hawkish wording detected; verify in the full source.")
    elif re.search(r"\b(dovish|easing bias|rate cuts ahead|lower rates|monetary easing|further easing)\b", content):
        tone = "dovish"
        reasons.append("Explicit dovish wording detected; verify in the full source.")
    elif re.search(r"\b(unchanged|maintain(ed)? the policy rate|held the policy rate|no change to the policy rate)\b", content):
        tone = "neutral"
        reasons.append("Headline or summary describes an unchanged policy setting; this does not establish the full forward guidance.")

    decision = "unknown"
    if re.search(r"\b(rate hike|hiked rates|raised (the )?(policy |cash |official cash )?rate|increased (the )?(policy |cash )?rate|ocr raised)\b", content):
        decision = "hike"
    elif re.search(r"\b(rate cut|cut rates|lowered (the )?(policy |cash |official cash )?rate|reduced (the )?(policy |cash )?rate|ocr lowered)\b", content):
        decision = "cut"
    elif re.search(r"\b(held (the )?(policy |cash |official cash )?rate|rate held|ocr held|maintained (the )?(policy |cash )?rate)\b", content):
        decision = "hold"

    rate_match = re.search(r"\b(?:to|at|of)\s+(\d{1,2}(?:\.\d{1,3})?)\s*%", title + " " + summary, re.I)
    policy_rate = float(rate_match.group(1)) if rate_match else None
    vote_match = re.search(r"\b(?:vote(?:d|s| split)?|voting|approved by|supported by)\b[^.\\n]{0,50}?\b(\d{1,2}\s*[-:]\s*\d{1,2})\b", title + " " + summary, re.I)
    vote_split = vote_match.group(1).replace(" ", "") if vote_match else ""

    published = _published_date(item.get("published"))
    now = datetime.now(timezone.utc)
    age_days = (now - published).days if published else None
    stale = age_days is not None and age_days > 180
    if stale:
        reasons.append("Publication is more than 180 days old; historical context only.")
    if not published:
        reasons.append("Publication date could not be parsed; freshness requires manual verification.")
    if not reasons:
        reasons.append("No strong policy classification keywords detected; manual review required.")

    confidence = 0.90 if category in high_categories else 0.78 if category in medium_categories else 0.65
    if category == "other":
        confidence = 0.45
    if not published:
        confidence = min(confidence, 0.55)

    return {
        "category": category, "relevance": relevance, "tone": tone,
        "decision": decision, "policy_rate": policy_rate, "vote_split": vote_split,
        "confidence": round(confidence, 2), "published_at": published.isoformat() if published else None,
        "age_days": age_days, "is_stale": stale, "reasons": reasons,
        "review_state": "needs_review"
    }

def build_router(engine, db_context, require_admin):
    router = APIRouter()
    with db_context() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_classifications (
            item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, category TEXT NOT NULL,
            relevance TEXT NOT NULL, tone TEXT NOT NULL, decision TEXT NOT NULL,
            policy_rate FLOAT, vote_split TEXT NOT NULL DEFAULT '',
            confidence FLOAT NOT NULL, published_at TEXT, age_days INTEGER,
            is_stale BOOLEAN NOT NULL DEFAULT FALSE, reasons TEXT NOT NULL,
            review_state TEXT NOT NULL DEFAULT 'needs_review', classified_at TEXT NOT NULL)"""))

    @router.post("/central-banks/classify", dependencies=[Depends(require_admin)])
    def classify_news(currency: str | None = None, status: str = "new",
                      limit: int = Query(default=200, ge=1, le=500)):
        if status not in ("new", "reviewed", "dismissed", "all"):
            raise HTTPException(400, "status must be new, reviewed, dismissed or all")
        clauses, params = [], {"limit": limit}
        if currency:
            cur = currency.upper()
            if cur not in ("USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD"):
                raise HTTPException(400, "Unsupported currency")
            clauses.append("currency=:currency")
            params["currency"] = cur
        if status != "all":
            clauses.append("status=:status")
            params["status"] = status
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            rows = conn.execute(text("SELECT * FROM central_bank_news" + where +
                " ORDER BY published DESC, fetched_at DESC LIMIT :limit"), params).mappings().all()
            saved = 0
            output = []
            now = datetime.now(timezone.utc).isoformat()
            for row in rows:
                item = dict(row)
                result = classify_announcement(item)
                conn.execute(text("""INSERT INTO central_bank_classifications
                    (item_key,currency,category,relevance,tone,decision,policy_rate,vote_split,
                     confidence,published_at,age_days,is_stale,reasons,review_state,classified_at)
                    VALUES(:item_key,:currency,:category,:relevance,:tone,:decision,:policy_rate,:vote_split,
                     :confidence,:published_at,:age_days,:is_stale,:reasons,:review_state,:classified_at)
                    ON CONFLICT(item_key) DO UPDATE SET category=:category,relevance=:relevance,
                     tone=:tone,decision=:decision,policy_rate=:policy_rate,vote_split=:vote_split,
                     confidence=:confidence,published_at=:published_at,age_days=:age_days,
                     is_stale=:is_stale,reasons=:reasons,review_state=:review_state,classified_at=:classified_at"""),
                    {"item_key": item["item_key"], "currency": item["currency"], **result,
                     "reasons": " | ".join(result["reasons"]), "classified_at": now})
                saved += 1
                output.append({"item_key": item["item_key"], "currency": item["currency"],
                               "title": item["title"], **result})
        return {"classified": saved, "results": output,
                "warning": "Rule-based triage only. Verify the full official source before approving any score change."}

    @router.get("/central-banks/intelligence")
    def get_intelligence(currency: str | None = None, relevance: str | None = None,
                         limit: int = Query(default=100, ge=1, le=500)):
        clauses, params = [], {"limit": limit}
        if currency:
            cur = currency.upper()
            if cur not in ("USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD"):
                raise HTTPException(400, "Unsupported currency")
            clauses.append("n.currency=:currency")
            params["currency"] = cur
        if relevance:
            if relevance not in ("high", "medium", "low"):
                raise HTTPException(400, "relevance must be high, medium or low")
            clauses.append("c.relevance=:relevance")
            params["relevance"] = relevance
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            rows = conn.execute(text("""SELECT n.item_key,n.currency,n.bank_name,n.title,n.link,
                n.published,n.summary,n.status,c.category,c.relevance,c.tone,c.decision,
                c.policy_rate,c.vote_split,c.confidence,c.age_days,c.is_stale,c.reasons,
                c.review_state,c.classified_at
                FROM central_bank_news n JOIN central_bank_classifications c ON n.item_key=c.item_key""" +
                where + " ORDER BY c.relevance ASC, n.published DESC LIMIT :limit"), params).mappings().all()
        return {"announcements": [dict(row) for row in rows], "count": len(rows),
                "note": "Classifications are preliminary rule-based triage, not verified policy assessments."}

    return router
