"""SEC EDGAR real-time 8-K filings (Atom feed of current filings).

EDGAR requires a descriptive User-Agent with a contact address and allows at
most 10 requests/second; we make 1-2 requests per scan.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone

import feedparser

from .. import db
from ..settings import get_settings
from ..util import http_get, log
from .base import NewsItem

FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
        "&start=0&count=100&output=atom")
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

ITEM_NAMES = {
    "1.01": "material definitive agreement", "1.02": "termination of material agreement",
    "1.03": "bankruptcy", "2.01": "acquisition/disposition completed", "2.02": "results of operations (earnings)",
    "2.03": "new financial obligation", "2.05": "restructuring/exit costs", "2.06": "material impairment",
    "3.01": "delisting notice", "3.02": "unregistered equity sale", "4.02": "non-reliance on financials",
    "5.01": "change in control", "5.02": "officer/director change", "5.07": "shareholder vote",
    "7.01": "Regulation FD disclosure", "8.01": "other material events", "9.01": "financial exhibits",
}

_last_req = 0.0


def _ua() -> str:
    s = get_settings()
    return s.sec_user_agent or f"Anchorline Capital Pilot {s.mail_address or 'contact@example.com'}"


def _get(url: str):
    global _last_req
    wait = 0.2 - (time.time() - _last_req)
    if wait > 0:
        time.sleep(wait)
    _last_req = time.time()
    return http_get(url, headers={"User-Agent": _ua(), "Accept-Encoding": "gzip, deflate"}, timeout=20)


def cik_map() -> dict[int, str]:
    cached = db.loads(db.kv_get("sec_cik_map"), None)
    ts = db.kv_get("sec_cik_map_ts")
    if cached and ts and (time.time() - float(ts)) < 86400:
        return {int(k): v for k, v in cached.items()}
    r = _get(TICKERS_URL)
    r.raise_for_status()
    data = r.json()
    m: dict[int, str] = {}
    for row in data.values():
        cik = int(row["cik_str"])
        m.setdefault(cik, row["ticker"].upper().replace("-", "."))
    db.kv_set("sec_cik_map", db.dumps({str(k): v for k, v in m.items()}))
    db.kv_set("sec_cik_map_ts", str(time.time()))
    return m


TITLE_RE = re.compile(r"^(?P<form>[^ ]+) - (?P<name>.+?) \((?P<cik>\d{10})\) \((?P<role>[^)]+)\)")
ITEMS_RE = re.compile(r"Item (\d\.\d\d)")


def fetch() -> list[NewsItem]:
    try:
        ciks = cik_map()
    except Exception as e:
        log.warning("EDGAR ticker map unavailable: %s", e)
        ciks = {}
    r = _get(FEED)
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    items: list[NewsItem] = []
    for e in feed.entries:
        m = TITLE_RE.match(e.get("title", ""))
        if not m or m.group("role") != "Filer":
            continue
        cik = int(m.group("cik"))
        ticker = ciks.get(cik)
        if not ticker:
            continue  # not a listed company we can trade
        summary_html = e.get("summary", "")
        item_codes = sorted(set(ITEMS_RE.findall(summary_html)))
        item_desc = ", ".join(f"Item {c} ({ITEM_NAMES.get(c, 'other')})" for c in item_codes) or "items not listed"
        try:
            pub = datetime.fromisoformat(e.get("updated").replace("Z", "+00:00"))
        except Exception:
            pub = datetime.now(timezone.utc)
        name = m.group("name").title()
        items.append(NewsItem(
            source="sec_edgar",
            url=e.get("link"),
            headline=f"{name} ({ticker}) filed Form {m.group('form')} with the SEC: {item_desc}",
            summary=re.sub(r"<[^>]+>", " ", summary_html)[:800],
            published_at=pub,
            tickers=[ticker],
            event_type="sec_filing_8k",
        ))
    return items
