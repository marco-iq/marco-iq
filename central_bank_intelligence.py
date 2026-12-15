from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urlparse
import re

import httpx
from openpyxl import load_workbook
from pypdf import PdfReader

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text

CATEGORIES = (
    "policy_decision", "meeting_minutes", "economic_projections",
    "monetary_policy_report", "central_bank_speech", "financial_stability",
    "research_or_statistics", "administrative_or_routine", "other"
)

OFFICIAL_HOSTS = {
    "USD": ("federalreserve.gov",),
    "EUR": ("ecb.europa.eu",),
    "GBP": ("bankofengland.co.uk",),
    "CHF": ("snb.ch",),
    "JPY": ("boj.or.jp",),
    "CAD": ("bankofcanada.ca",),
    "AUD": ("rba.gov.au",),
    "NZD": ("rbnz.govt.nz",),
}

class _AnnouncementText(HTMLParser):
    """Extract readable announcement text while excluding navigation and scripts."""
    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "title":
            self.in_title = True
        if tag in self.SKIP:
            self.hidden.append(tag)
        if not self.hidden and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self.in_title = False
        if tag in self.hidden:
            index = len(self.hidden) - 1 - self.hidden[::-1].index(tag)
            self.hidden = self.hidden[:index]
        if not self.hidden and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        value = (data or "").strip()
        if not value:
            return
        if self.in_title:
            self.title_parts.append(value)
        if not self.hidden:
            self.parts.append(value)

    def result(self):
        body = re.sub(r"[ \t]+", " ", " ".join(self.parts))
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        return " ".join(self.title_parts).strip(), body[:100000]

def _secure_official_url(currency, url):
    """Upgrade legacy HTTP links only when their host is an approved central bank."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        approved = any(host == domain or host.endswith("." + domain)
                       for domain in OFFICIAL_HOSTS.get(currency, ()))
        if approved and parsed.scheme.lower() == "http":
            return parsed._replace(scheme="https").geturl()
    except (TypeError, ValueError):
        pass
    return url

def _is_official_url(currency, url):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return parsed.scheme == "https" and any(
            host == domain or host.endswith("." + domain)
            for domain in OFFICIAL_HOSTS.get(currency, ())
        )
    except (TypeError, ValueError):
        return False

def _extract_document_text(content, content_type, fallback_title="", source_url=""):
    """Extract text from official HTML, PDF, or XLSX documents."""
    content_type = (content_type or "").lower()
    if "html" in content_type:
        parser = _AnnouncementText()
        parser.feed(content.decode("utf-8", errors="replace"))
        title, body = parser.result()
        return title or fallback_title, body
    if "pdf" in content_type or content[:5] == b"%PDF-":
        reader = PdfReader(BytesIO(content), strict=False)
        parts = []
        for page_number, page in enumerate(reader.pages):
            if page_number >= 200:
                break
            page_text = page.extract_text() or ""
            if page_text.strip():
                parts.append(page_text)
        return fallback_title, "\n".join(parts)[:100000]
    source_path = urlparse(source_url).path.lower() if source_url else ""
    is_xlsx = ("spreadsheetml" in content_type or "excel" in content_type
               or source_path.endswith(".xlsx"))
    if is_xlsx:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
        parts = []
        try:
            for sheet in workbook.worksheets:
                parts.append(f"Sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    values = [str(value).strip() for value in row if value is not None and str(value).strip()]
                    if values:
                        parts.append(" | ".join(values))
                    if sum(len(part) for part in parts) >= 100000:
                        break
                if sum(len(part) for part in parts) >= 100000:
                    break
        finally:
            workbook.close()
        return fallback_title, "\n".join(parts)[:100000]
    raise ValueError("Unsupported official document content type: " + (content_type or "unknown"))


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
    full_text = item.get("full_text") or ""
    source_text = title + " " + summary + " " + full_text
    content = source_text.lower()
    metadata_content = (title + " " + summary).lower()
    reasons = []

    patterns = [
        ("policy_decision", r"\b(rate decision|interest rate decision|policy rate decision|cash rate decision|official cash rate decision|ocr held|ocr lowered|ocr raised|ocr increased|rate held|rates held|rate cut|rate hike|rate increase|rate decreased|rate reduced|raises? the policy rate|raised the policy rate|maintains? the policy rate|leaves? the policy rate unchanged|monetary policy decision|fomc statement|monetary policy statement|monetary policy assessment)\b"),
        ("meeting_minutes", r"\b(monetary policy committee minutes|mpc minutes|fomc minutes|minutes of the federal open market committee|federal open market committee minutes|monetary policy committee meeting record|minutes of the monetary policy committee|minutes of the bank of japan policy board|policy board meeting minutes)\b"),
        ("economic_projections", r"\b(economic projections|summary of economic projections|staff projections|inflation forecast|growth forecast|outlook projections)\b"),
        ("monetary_policy_report", r"\b(monetary policy report|monetary policy review|inflation report|statement on monetary policy)\b"),
        ("central_bank_speech", r"\b(speech|remarks|address|interview|governor .* said|governor .* speaks|testimony)\b"),
        ("financial_stability", r"\b(financial stability|systemic risk|financial policy committee|banking stability|macroprudential)\b"),
        ("research_or_statistics", r"\b(statistics|statistical release|data release|research paper|analytical note|working paper|survey|indicators for|government bonds held)\b"),
        ("administrative_or_routine", r"\b(appointment|procurement|tender|consultation|recruitment|annual accounts|annual report|website update|restructure|organizational change)\b"),
    ]
    category = "other"
    for candidate, pattern in patterns:
        if re.search(pattern, metadata_content, re.I):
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
    tone_eligible = category in {"policy_decision", "central_bank_speech"}
    if tone_eligible and re.search(r"\b(hawkish|more restrictive|further tightening|additional tightening|raise rates|higher for longer)\b", content):
        tone = "hawkish"
        reasons.append("Explicit hawkish wording detected; verify in the full source.")
    elif tone_eligible and re.search(r"\b(dovish|easing bias|rate cuts ahead|lower rates|monetary easing|further easing)\b", content):
        tone = "dovish"
        reasons.append("Explicit dovish wording detected; verify in the full source.")
    elif tone_eligible and re.search(r"\b(unchanged|maintain(s|ed)? the policy rate|held the policy rate|ocr held|no change to the policy rate)\b", content):
        tone = "neutral"
        reasons.append("Headline or summary describes an unchanged policy setting; this does not establish the full forward guidance.")

    decision = "unknown"
    if category == "policy_decision" and (re.search(r"\b(rate hike|hiked rates|raised (the )?(policy |cash |official cash )?rate|raises? (the )?(policy |cash |official cash )?rate|increased (the )?(policy |cash )?rate|ocr raised|ocr increased)\b", content)
            or re.search(r"\b(decided to|decision to) raise\b[^.\n]{0,120}\b(rate|target range)\b", content)):
        decision = "hike"
    elif category == "policy_decision" and (re.search(r"\b(rate cut|cut rates|lowered (the )?(policy |cash |official cash )?rate|reduced (the )?(policy |cash )?rate|ocr lowered)\b", content)
            or re.search(r"\b(decided to|decision to) lower\b[^.\n]{0,120}\b(rate|target range)\b", content)):
        decision = "cut"
    elif category == "policy_decision" and (re.search(r"\b(held (the )?(policy |cash |official cash )?rate|rate held|ocr held|maintain(s|ed)? (the )?(policy |cash |official cash )?rate)\b", content) or re.search(r"\b(leaves?|leaving)\b[^.\n]{0,100}\b(policy |cash |official cash )?rate\b[^.\n]{0,80}\b(unchanged|at the same level)\b", content)):
        decision = "hold"

    # Preserve a published target range as a range; do not collapse it to a misleading single rate.
    range_match = re.search(
        r"\bto\s+(\d{1,2}(?:\.\d{1,3})?)\s+to\s+(\d{1,2}(?:\.\d{1,3}|-\d+/\d+)?)\s+percent\b",
        source_text, re.I
    ) if category == "policy_decision" else None
    policy_rate_range = ""
    if range_match:
        lower = float(range_match.group(1))
        upper_raw = range_match.group(2)
        if "-" in upper_raw and "/" in upper_raw:
            whole, fraction = upper_raw.split("-", 1)
            numerator, denominator = fraction.split("/", 1)
            upper = float(whole) + float(numerator) / float(denominator)
        else:
            upper = float(upper_raw)
        policy_rate_range = f"{lower:.2f}%–{upper:.2f}%"
        policy_rate = None
    elif category == "policy_decision":
        rate_match = re.search(r"\b(?:deposit facility rate|main refinancing operations rate|marginal lending facility rate|policy rate|cash rate|official cash rate|target rate|ocr)\b[^.\n]{0,100}?\b(?:to|at|of)\s+(\d{1,2}(?:\.\d{1,3})?[¼½¾]?)\s*%", source_text, re.I)
        if rate_match:
            rate_raw = rate_match.group(1)
            fraction = {"¼": 0.25, "½": 0.50, "¾": 0.75}
            policy_rate = float(rate_raw[:-1]) + fraction.get(rate_raw[-1], 0.0) if rate_raw[-1] in fraction else float(rate_raw)
        else:
            policy_rate = None
    else:
        policy_rate = None

    # Central-bank statements commonly phrase this as "approved ... by a 12-0 vote".
    vote_match = (
        re.search(r"\b(\d{1,2})\s*[-:]\s*(\d{1,2})\s+vote\b", source_text, re.I)
        or re.search(r"\b(?:vote(?:d|s| split)?|voting|approved by|supported by)\b[^.\n]{0,80}?\b(\d{1,2})\s*[-:]\s*(\d{1,2})\b", source_text, re.I)
    )
    vote_split = f"{vote_match.group(1)}-{vote_match.group(2)}" if vote_match else ""

    # A hike/cut is an action-based tone signal, not a claim about forward guidance.
    if tone == "unclear" and decision == "hike":
        tone = "hawkish"
        reasons.append("Policy action was a rate hike; forward guidance still requires manual review.")
    elif tone == "unclear" and decision == "cut":
        tone = "dovish"
        reasons.append("Policy action was a rate cut; forward guidance still requires manual review.")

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
        "decision": decision, "policy_rate": policy_rate, "policy_rate_range": policy_rate_range,
        "vote_split": vote_split,
        "confidence": round(confidence, 2), "published_at": published.isoformat() if published else None,
        "age_days": age_days, "is_stale": stale, "reasons": reasons,
        "review_state": "needs_review",
        "source_document_available": bool(full_text),
        "source_text_chars": len(full_text)
    }

def build_router(engine, db_context, require_admin):
    router = APIRouter()
    with db_context() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_classifications (
            item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, category TEXT NOT NULL,
            relevance TEXT NOT NULL, tone TEXT NOT NULL, decision TEXT NOT NULL,
            policy_rate FLOAT, policy_rate_range TEXT NOT NULL DEFAULT '', vote_split TEXT NOT NULL DEFAULT '',
            confidence FLOAT NOT NULL, published_at TEXT, age_days INTEGER,
            is_stale BOOLEAN NOT NULL DEFAULT FALSE, reasons TEXT NOT NULL,
            review_state TEXT NOT NULL DEFAULT 'needs_review', classified_at TEXT NOT NULL)"""))
        conn.execute(text("ALTER TABLE central_bank_classifications ADD COLUMN IF NOT EXISTS policy_rate_range TEXT NOT NULL DEFAULT ''"))

    with db_context() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_documents (
            item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, source_url TEXT NOT NULL,
            final_url TEXT NOT NULL DEFAULT '', page_title TEXT NOT NULL DEFAULT '',
            content_type TEXT NOT NULL DEFAULT '', http_status INTEGER,
            body_text TEXT NOT NULL DEFAULT '', body_hash TEXT NOT NULL DEFAULT '',
            extraction_status TEXT NOT NULL DEFAULT 'pending',
            error TEXT NOT NULL DEFAULT '', fetched_at TEXT NOT NULL)"""))

    @router.post("/central-banks/fetch-full", dependencies=[Depends(require_admin)])
    def fetch_full_announcements(currency: str | None = None, status: str = "new",
                                 limit: int = Query(default=20, ge=1, le=100)):
        if status not in ("new", "reviewed", "dismissed", "all"):
            raise HTTPException(400, "status must be new, reviewed, dismissed or all")
        clauses, params = [], {"limit": limit}
        currencies = [x.strip().upper() for x in currency.split(",") if x.strip()] if currency else []
        invalid = [cur for cur in currencies if cur not in OFFICIAL_HOSTS]
        if invalid:
            raise HTTPException(400, "Unsupported currency: " + ", ".join(invalid))
        if len(currencies) == 1:
            clauses.append("currency=:currency")
            params["currency"] = currencies[0]
        elif currencies:
            placeholders = []
            for index, cur in enumerate(currencies):
                key = f"currency_{index}"
                placeholders.append(":" + key)
                params[key] = cur
            clauses.append("currency IN (" + ",".join(placeholders) + ")")
        if status != "all":
            clauses.append("status=:status")
            params["status"] = status
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            if len(currencies) > 1:
                query = ("SELECT item_key,currency,title,link FROM ("
                         "SELECT item_key,currency,title,link,"
                         "ROW_NUMBER() OVER (PARTITION BY currency ORDER BY published DESC) AS row_num "
                         "FROM central_bank_news" + where + ") ranked "
                         "WHERE row_num <= :limit ORDER BY currency,row_num")
            else:
                query = ("SELECT item_key,currency,title,link FROM central_bank_news" +
                         where + " ORDER BY published DESC LIMIT :limit")
            rows = conn.execute(text(query), params).mappings().all()

        fetched_at = datetime.now(timezone.utc).isoformat()
        results = []
        headers = {"User-Agent": "MarcoIQ/1.0 (official central-bank announcement reader)"}
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True,
                          max_redirects=5, headers=headers) as client:
            for row in rows:
                item = dict(row)
                source_url = (item.get("link") or "").strip()
                request_url = _secure_official_url(item["currency"], source_url)
                doc = {
                    "item_key": item["item_key"], "currency": item["currency"],
                    "source_url": source_url, "final_url": "", "page_title": "",
                    "content_type": "", "http_status": None, "body_text": "",
                    "body_hash": "", "extraction_status": "failed", "error": "",
                    "fetched_at": fetched_at
                }
                try:
                    if not _is_official_url(item["currency"], request_url):
                        raise ValueError("Source URL is not on the approved HTTPS official domain for this central bank.")
                    response = client.get(request_url)
                    doc["http_status"] = response.status_code
                    doc["final_url"] = str(response.url)
                    doc["content_type"] = response.headers.get("content-type", "").split(";")[0].lower()
                    if not _is_official_url(item["currency"], doc["final_url"]):
                        raise ValueError("Redirect left the approved official central-bank domain.")
                    response.raise_for_status()
                    if len(response.content) > 15 * 1024 * 1024:
                        raise ValueError("Official document exceeds the 15 MB extraction safety limit.")
                    try:
                        page_title, body_text = _extract_document_text(
                            response.content, doc["content_type"], item["title"], doc["final_url"])
                    except Exception as exc:
                        doc["extraction_status"] = "unsupported_content_type"
                        doc["error"] = ("Document parser could not extract this file: " + str(exc))[:1000]
                    else:
                        doc["page_title"] = page_title or item["title"]
                        doc["body_text"] = body_text
                        doc["body_hash"] = sha256(body_text.encode("utf-8")).hexdigest() if body_text else ""
                        doc["extraction_status"] = "ok" if len(body_text) >= 200 else "thin_content"
                        if doc["extraction_status"] != "ok":
                            doc["error"] = "Document returned too little readable text; scanned PDFs may require OCR or the file may contain limited text."
                except (httpx.HTTPError, ValueError) as exc:
                    doc["error"] = str(exc)[:1000]
                with db_context() as conn:
                    conn.execute(text("""INSERT INTO central_bank_documents
                        (item_key,currency,source_url,final_url,page_title,content_type,http_status,
                         body_text,body_hash,extraction_status,error,fetched_at)
                        VALUES(:item_key,:currency,:source_url,:final_url,:page_title,:content_type,:http_status,
                         :body_text,:body_hash,:extraction_status,:error,:fetched_at)
                        ON CONFLICT(item_key) DO UPDATE SET source_url=:source_url,final_url=:final_url,
                         page_title=:page_title,content_type=:content_type,http_status=:http_status,
                         body_text=:body_text,body_hash=:body_hash,extraction_status=:extraction_status,
                         error=:error,fetched_at=:fetched_at"""), doc)
                results.append({
                    "item_key": item["item_key"], "currency": item["currency"],
                    "title": item["title"], "extraction_status": doc["extraction_status"],
                    "http_status": doc["http_status"], "characters": len(doc["body_text"]),
                    "page_title": doc["page_title"], "preview": doc["body_text"][:500],
                    "error": doc["error"]
                })
        return {"fetched": len(results), "successful": sum(1 for x in results if x["extraction_status"] == "ok"),
                "results": results,
                "warning": "Full-page text is evidence for review only. This endpoint does not classify policy or change scores."}

    @router.get("/central-banks/documents")
    def get_full_documents(currency: str | None = None, item_key: str | None = None,
                           limit: int = Query(default=20, ge=1, le=100),
                           max_chars: int = Query(default=12000, ge=500, le=30000)):
        clauses, params = [], {"limit": limit}
        if currency:
            cur = currency.upper()
            if cur not in OFFICIAL_HOSTS:
                raise HTTPException(400, "Unsupported currency")
            clauses.append("currency=:currency")
            params["currency"] = cur
        if item_key:
            clauses.append("item_key=:item_key")
            params["item_key"] = item_key
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            rows = conn.execute(text(
                "SELECT item_key,currency,source_url,final_url,page_title,content_type,http_status," +
                "body_text,body_hash,extraction_status,error,fetched_at FROM central_bank_documents" +
                where + " ORDER BY fetched_at DESC LIMIT :limit"), params).mappings().all()
        documents = []
        for row in rows:
            doc = dict(row)
            doc["body_text"] = (doc.get("body_text") or "")[:max_chars]
            doc["truncated"] = len(doc.get("body_text") or "") >= max_chars
            documents.append(doc)
        return {"documents": documents, "count": len(documents)}

    @router.post("/central-banks/classify", dependencies=[Depends(require_admin)])
    def classify_news(currency: str | None = None, status: str = "new",
                      limit: int = Query(default=200, ge=1, le=500)):
        if status not in ("new", "reviewed", "dismissed", "all"):
            raise HTTPException(400, "status must be new, reviewed, dismissed or all")
        clauses, params = [], {"limit": limit}
        supported_currencies = {"USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD"}
        currencies = [x.strip().upper() for x in currency.split(",") if x.strip()] if currency else []
        invalid = [cur for cur in currencies if cur not in supported_currencies]
        if invalid:
            raise HTTPException(400, "Unsupported currency: " + ", ".join(invalid))
        if len(currencies) == 1:
            clauses.append("currency=:currency")
            params["currency"] = currencies[0]
        elif currencies:
            placeholders = []
            for index, cur in enumerate(currencies):
                key = f"currency_{index}"
                placeholders.append(":" + key)
                params[key] = cur
            clauses.append("currency IN (" + ",".join(placeholders) + ")")
        if status != "all":
            clauses.append("status=:status")
            params["status"] = status
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            rows = conn.execute(text("SELECT n.*, COALESCE(d.body_text,'') AS full_text " +
                "FROM central_bank_news n LEFT JOIN central_bank_documents d ON n.item_key=d.item_key" +
                where.replace("currency IN", "n.currency IN").replace("currency=", "n.currency=").replace("status=", "n.status=") +
                " ORDER BY n.published DESC, n.fetched_at DESC LIMIT :limit"), params).mappings().all()
            saved = 0
            output = []
            now = datetime.now(timezone.utc).isoformat()
            for row in rows:
                item = dict(row)
                result = classify_announcement(item)
                conn.execute(text("""INSERT INTO central_bank_classifications
                    (item_key,currency,category,relevance,tone,decision,policy_rate,policy_rate_range,vote_split,
                     confidence,published_at,age_days,is_stale,reasons,review_state,classified_at)
                    VALUES(:item_key,:currency,:category,:relevance,:tone,:decision,:policy_rate,:policy_rate_range,:vote_split,
                     :confidence,:published_at,:age_days,:is_stale,:reasons,:review_state,:classified_at)
                    ON CONFLICT(item_key) DO UPDATE SET category=:category,relevance=:relevance,
                     tone=:tone,decision=:decision,policy_rate=:policy_rate,policy_rate_range=:policy_rate_range,vote_split=:vote_split,
                     confidence=:confidence,published_at=:published_at,age_days=:age_days,
                     is_stale=:is_stale,reasons=:reasons,review_state=:review_state,classified_at=:classified_at"""),
                    {"item_key": item["item_key"], "currency": item["currency"], **result,
                     "reasons": " | ".join(result["reasons"]), "classified_at": now})
                saved += 1
                output.append({"item_key": item["item_key"], "currency": item["currency"],
                               "title": item["title"], **result})
        return {"classified": saved, "results": output,
                "warning": "Rule-based triage only. Verify the full official source before approving any score change."}

    # Idempotency ledger: a qualifying official policy action may affect the
    # central pillar once only. This deliberately excludes holds, speeches,
    # projections and inferred forward guidance.
    with db_context() as conn:
        conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_auto_applications (
            item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, decision TEXT NOT NULL,
            score FLOAT NOT NULL, applied_at TEXT NOT NULL)"""))

    @router.post("/central-banks/apply-high-confidence", dependencies=[Depends(require_admin)])
    def apply_high_confidence_policy_actions():
        """Apply only explicit, recent, fully extracted official rate hikes/cuts."""
        now = datetime.now(timezone.utc)
        with db_context() as conn:
            rows = conn.execute(text("""SELECT n.item_key,n.currency,n.bank_name,n.title,n.link,
                    n.published,c.category,c.decision,c.policy_rate,c.policy_rate_range,
                    c.confidence,c.published_at,c.is_stale,c.review_state,
                    d.body_text,d.extraction_status,d.final_url
                FROM central_bank_news n
                JOIN central_bank_classifications c ON c.item_key=n.item_key
                JOIN central_bank_documents d ON d.item_key=n.item_key
                LEFT JOIN central_bank_auto_applications a ON a.item_key=n.item_key
                WHERE a.item_key IS NULL AND c.category='policy_decision'
                  AND c.confidence >= 0.90 AND c.is_stale=FALSE
                  AND d.extraction_status='ok' AND LENGTH(d.body_text) >= 500
                  AND c.published_at IS NOT NULL
                ORDER BY c.published_at DESC LIMIT 100""")).mappings().all()

            candidates = []
            for row in rows:
                published = _published_date(row["published_at"])
                if not published or (now - published).days > 60:
                    continue
                title = row["title"] or ""
                body = row["body_text"] or ""
                official_url = row["final_url"] or row["link"] or ""
                if not _is_official_url(row["currency"], official_url):
                    continue
                # Require an unambiguous action phrase in the official headline,
                # the same action in extracted official text, and a parsed new rate.
                hike_title = re.search(
                    r"\b(?:raises?|increases?)\s+(?:the\s+)?(?:policy|cash|official cash|target|interest)\s+rate\b|\brate hike\b|\bhikes? rates\b",
                    title, re.I)
                cut_title = re.search(
                    r"\b(?:cuts?|lowers?|reduces?)\s+(?:the\s+)?(?:policy|cash|official cash|target|interest)\s+rate\b|\brate cut\b|\bcuts? rates\b",
                    title, re.I)
                decision = "hike" if hike_title and row["decision"] == "hike" else (
                    "cut" if cut_title and row["decision"] == "cut" else None)
                if not decision or (row["policy_rate"] is None and not row["policy_rate_range"]):
                    continue
                body_action = (
                    re.search(r"\b(?:raise|raises|raised|increase|increases|increased)\b[^.]{0,180}\b(?:policy|cash|official cash|target|interest) rate\b", body, re.I)
                    if decision == "hike" else
                    re.search(r"\b(?:cut|cuts|cutting|lower|lowers|lowered|reduce|reduces|reduced)\b[^.]{0,180}\b(?:policy|cash|official cash|target|interest) rate\b", body, re.I)
                )
                if not body_action:
                    continue
                candidates.append((row, decision))
            # Only the newest qualifying policy action per currency is applied.
            newest = {}
            for row, decision in candidates:
                cur = row["currency"]
                if cur not in newest:
                    newest[cur] = (row, decision)

            applied = []
            for currency, (row, decision) in newest.items():
                published = _published_date(row["published_at"])
                if not published:
                    continue
                score = 1.0 if decision == "hike" else -1.0
                applied_at = now.isoformat()
                explanation = (
                    f"Automated limited central-bank action signal: {row['bank_name']} "
                    f"official policy-decision headline explicitly indicates a {decision}; "
                    f"the full official document was successfully extracted and independently "
                    f"matched the action wording. Published {row['published_at']}. "
                    f"New policy rate: {row['policy_rate'] if row['policy_rate'] is not None else row['policy_rate_range']}. "
                    f"Central pillar set to {score:+.1f}/5. This does not infer forward guidance, "
                    f"market surprise, voting balance, or the expected path of rates."
                )
                existing = conn.execute(text(
                    "SELECT pillars FROM scores WHERE currency=:currency"),
                    {"currency": currency}).mappings().first()
                if not existing:
                    continue
                import json
                pillars = json.loads(existing["pillars"])
                previous = sum(float(pillars.get(k, 0)) * weight for k, weight in
                    {"fundamentals": .30, "central": .25, "yields": .20, "inflation": .15, "risk": .10}.items())
                pillars["central"] = score
                new_total = sum(max(-5, min(5, float(pillars.get(k, 0)))) * weight for k, weight in
                    {"fundamentals": .30, "central": .25, "yields": .20, "inflation": .15, "risk": .10}.items())
                conn.execute(text("""INSERT INTO central_bank_assessments
                    (currency,bank_name,policy_rate,decision_date,decision,vote_split,guidance,
                     balance_sheet_stance,market_expectation,score,explanation,source_name,source_url,assessed_at)
                    VALUES(:currency,:bank_name,:policy_rate,:decision_date,:decision,'','unknown',
                     'unknown','unknown',:score,:explanation,'Official central-bank automation',
                     :source_url,:assessed_at)"""), {
                    "currency": currency, "bank_name": row["bank_name"],
                    "policy_rate": row["policy_rate"], "decision_date": published.date().isoformat(),
                    "decision": decision, "score": score, "explanation": explanation,
                    "source_url": row["final_url"] or row["link"], "assessed_at": applied_at})
                conn.execute(text("""UPDATE scores SET pillars=:pillars,previous_score=:previous,
                    updated_at=:updated,explanation=:explanation WHERE currency=:currency"""), {
                    "pillars": json.dumps(pillars), "previous": round(previous, 3),
                    "updated": applied_at, "explanation": explanation, "currency": currency})
                conn.execute(text("""INSERT INTO central_bank_auto_applications
                    (item_key,currency,decision,score,applied_at)
                    VALUES(:item_key,:currency,:decision,:score,:applied_at)"""), {
                    "item_key": row["item_key"], "currency": currency,
                    "decision": decision, "score": score, "applied_at": applied_at})
                conn.execute(text("""UPDATE central_bank_classifications
                    SET review_state='auto_applied_limited_action_signal'
                    WHERE item_key=:item_key"""), {"item_key": row["item_key"]})
                applied.append({"currency": currency, "bank_name": row["bank_name"],
                    "decision": decision, "central_score": score, "new_total_score": round(new_total, 3),
                    "item_key": row["item_key"], "source_url": row["final_url"] or row["link"]})
        return {"applied": len(applied), "results": applied,
            "policy": "Only recent, high-confidence, fully extracted official rate hikes/cuts with explicit headline and document confirmation are applied. Holds, speeches, projections, ambiguous items and inferred guidance remain review-only."}

    @router.get("/central-banks/diagnostics")
    def central_bank_diagnostics():
        """Summarize feed, extraction and classification coverage without exposing source text."""
        with db_context() as conn:
            news_total = conn.execute(text("SELECT COUNT(*) FROM central_bank_news")).scalar() or 0
            news_by_currency = conn.execute(text(
                "SELECT currency, COUNT(*) AS total FROM central_bank_news GROUP BY currency ORDER BY currency"
            )).mappings().all()
            extraction_by_status = conn.execute(text(
                "SELECT extraction_status, COUNT(*) AS total FROM central_bank_documents "
                "GROUP BY extraction_status ORDER BY extraction_status"
            )).mappings().all()
            extraction_by_currency = conn.execute(text(
                "SELECT currency, extraction_status, COUNT(*) AS total FROM central_bank_documents "
                "GROUP BY currency, extraction_status ORDER BY currency, extraction_status"
            )).mappings().all()
            classified_total = conn.execute(text(
                "SELECT COUNT(*) FROM central_bank_classifications"
            )).scalar() or 0
            classified_by_category = conn.execute(text(
                "SELECT category, COUNT(*) AS total FROM central_bank_classifications "
                "GROUP BY category ORDER BY total DESC, category"
            )).mappings().all()
            error_samples = conn.execute(text(
                "SELECT currency, source_url, final_url, extraction_status, http_status, error FROM central_bank_documents "
                "WHERE extraction_status <> 'ok' ORDER BY fetched_at DESC LIMIT 15"
            )).mappings().all()
        return {
            "news_total": news_total,
            "news_by_currency": [dict(row) for row in news_by_currency],
            "extraction_by_status": [dict(row) for row in extraction_by_status],
            "extraction_by_currency": [dict(row) for row in extraction_by_currency],
            "classified_total": classified_total,
            "classified_by_category": [dict(row) for row in classified_by_category],
            "recent_extraction_errors": [dict(row) for row in error_samples],
            "note": "Diagnostics only. Classification is review-only; a separate guarded apply-high-confidence step can score only explicit, recent, fully extracted official rate hikes/cuts."
        }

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
                c.policy_rate,c.policy_rate_range,c.vote_split,c.confidence,c.age_days,c.is_stale,c.reasons,
                c.review_state,c.classified_at
                FROM central_bank_news n JOIN central_bank_classifications c ON n.item_key=c.item_key""" +
                where + " ORDER BY c.relevance ASC, n.published DESC LIMIT :limit"), params).mappings().all()
        return {"announcements": [dict(row) for row in rows], "count": len(rows),
                "note": "Classifications are preliminary rule-based triage, not verified policy assessments."}

    return router
