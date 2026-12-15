from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
import re
import xml.etree.ElementTree as ET

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text

CENTRAL_BANK_FEEDS = {
    "USD": {"bank": "Federal Reserve", "name": "Monetary policy press releases", "url": "https://www.federalreserve.gov/feeds/press_monetary.xml"},
    "EUR": {"bank": "European Central Bank", "name": "Press releases and speeches", "url": "https://www.ecb.europa.eu/rss/press.html"},
    "GBP": {"bank": "Bank of England", "name": "News", "url": "https://www.bankofengland.co.uk/rss/news"},
    "CHF": {"bank": "Swiss National Bank", "name": "New on the website", "url": "https://www.snb.ch/public/rss/en/news"},
    "JPY": {"bank": "Bank of Japan", "name": "What's New (English)", "url": "https://www.boj.or.jp/en/rss/whatsnew.xml"},
    "CAD": {"bank": "Bank of Canada", "name": "Press releases", "url": "https://www.bankofcanada.ca/content_type/press-releases/feed/"},
    "AUD": {"bank": "Reserve Bank of Australia", "name": "Media releases", "url": "https://www.rba.gov.au/rss/rss-cb-media-releases.xml"},
    "NZD": {"bank": "Reserve Bank of New Zealand", "name": "News and media releases", "url": "https://www.rbnz.govt.nz/feeds/news"},
}


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(element, names):
    for child in list(element):
        if _local(child.tag) in names:
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href")
            if href:
                return href.strip()
    return ""


def _clean(value, limit=4000):
    value = unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return re.sub(r"\s+", " ", value).strip()[:limit]


def _parse_feed(xml_text):
    root = ET.fromstring(xml_text)
    entries = []
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        title = _clean(_child_text(node, {"title"}), 500)
        link = _child_text(node, {"link"})
        guid = _child_text(node, {"guid", "id"})
        published = _child_text(node, {"pubdate", "published", "updated", "date", "issued"})
        summary = _clean(_child_text(node, {"description", "summary", "encoded", "content"}), 4000)
        if title or link:
            entries.append({"title": title or "Untitled release", "link": link, "guid": guid,
                            "published": published, "summary": summary})
    return entries


def build_router(engine, db_context, require_admin):
    router = APIRouter()
    with db_context() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_news (
                item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, bank_name TEXT NOT NULL,
                feed_name TEXT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL DEFAULT '',
                published TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new')"""))
        else:
            conn.execute(text("""CREATE TABLE IF NOT EXISTS central_bank_news (
                item_key TEXT PRIMARY KEY, currency TEXT NOT NULL, bank_name TEXT NOT NULL,
                feed_name TEXT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL DEFAULT '',
                published TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new')"""))

    @router.get("/central-banks/feeds")
    def list_central_bank_feeds():
        return {"feeds": [{"currency": cur, **cfg, "type": "official RSS/Atom"} for cur, cfg in CENTRAL_BANK_FEEDS.items()],
                "count": len(CENTRAL_BANK_FEEDS),
                "note": "Official publication feeds. Most items remain evidence/review-only; narrowly gated, recent official rate hikes/cuts may be applied by the central-bank scoring workflow."}

    @router.post("/central-banks/ingest", dependencies=[Depends(require_admin)])
    def ingest_central_bank_feeds(currency: str | None = None):
        selected = CENTRAL_BANK_FEEDS
        if currency:
            cur = currency.upper()
            if cur not in CENTRAL_BANK_FEEDS:
                raise HTTPException(400, "Unsupported currency")
            selected = {cur: CENTRAL_BANK_FEEDS[cur]}
        fetched_at = datetime.now(timezone.utc).isoformat()
        results = []
        total_saved = 0
        errors = []
        headers = {"User-Agent": "MarcoIQ/1.0 (+official central-bank feed reader)"}
        try:
            with httpx.Client(timeout=httpx.Timeout(25.0, connect=10.0), follow_redirects=True, headers=headers) as client:
                for cur, cfg in selected.items():
                    try:
                        response = client.get(cfg["url"])
                        response.raise_for_status()
                        entries = _parse_feed(response.text)
                        saved = 0
                        with db_context() as conn:
                            for item in entries:
                                identity = item["guid"] or item["link"] or (item["title"] + item["published"])
                                item_key = sha256((cur + "|" + identity).encode("utf-8")).hexdigest()
                                result = conn.execute(text("""INSERT INTO central_bank_news
                                    (item_key,currency,bank_name,feed_name,title,link,published,summary,fetched_at,status)
                                    VALUES(:key,:currency,:bank,:feed,:title,:link,:published,:summary,:fetched,'new')
                                    ON CONFLICT(item_key) DO NOTHING"""), {
                                    "key": item_key, "currency": cur, "bank": cfg["bank"], "feed": cfg["name"],
                                    "title": item["title"], "link": item["link"], "published": item["published"],
                                    "summary": item["summary"], "fetched": fetched_at})
                                saved += max(0, result.rowcount or 0)
                        total_saved += saved
                        results.append({"currency": cur, "bank": cfg["bank"], "items_found": len(entries),
                                        "new_items_saved": saved, "status": "ok"})
                    except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
                        errors.append({"currency": cur, "bank": cfg["bank"], "error": str(exc)[:500]})
                        results.append({"currency": cur, "bank": cfg["bank"], "status": "error"})
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Central-bank feed request failed: " + str(exc))
        return {"provider": "Official central-bank RSS/Atom feeds", "fetched_at": fetched_at,
                "new_items_saved": total_saved, "results": results, "errors": errors,
                "warning": "Headlines are collected for review only. No score is changed by feed ingestion."}

    @router.get("/central-banks/news")
    def get_central_bank_news(currency: str | None = None, status: str = "new",
                              limit: int = Query(default=100, ge=1, le=500)):
        clauses = []
        params = {"limit": limit}
        if currency:
            cur = currency.upper()
            if cur not in CENTRAL_BANK_FEEDS:
                raise HTTPException(400, "Unsupported currency")
            clauses.append("currency=:currency")
            params["currency"] = cur
        if status != "all":
            if status not in ("new", "reviewed", "dismissed"):
                raise HTTPException(400, "status must be new, reviewed, dismissed or all")
            clauses.append("status=:status")
            params["status"] = status
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with db_context() as conn:
            rows = conn.execute(text("SELECT * FROM central_bank_news" + where +
                " ORDER BY published DESC, fetched_at DESC LIMIT :limit"), params).mappings().all()
        return {"news": [dict(row) for row in rows], "count": len(rows)}

    @router.post("/central-banks/news/{item_key}/status", dependencies=[Depends(require_admin)])
    def update_central_bank_news_status(item_key: str, status: str = Query(...)):
        if status not in ("reviewed", "dismissed"):
            raise HTTPException(400, "status must be reviewed or dismissed")
        with db_context() as conn:
            result = conn.execute(text("UPDATE central_bank_news SET status=:status WHERE item_key=:key"),
                                  {"status": status, "key": item_key})
            if result.rowcount == 0:
                raise HTTPException(404, "Central-bank news item not found")
        return {"item_key": item_key, "status": status, "saved": True}

    return router
