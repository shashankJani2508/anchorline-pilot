"""Source registry (R8) and the shared store for news items."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import db
from ..util import sha256

# name, kind, description, url, starting trust (primary sources higher)
SOURCE_REGISTRY = [
    ("sec_edgar", "regulator filing", "SEC EDGAR real-time 8-K filings (primary source)",
     "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent", 1.2),
    ("alpaca_news", "news wire", "Alpaca News API (Benzinga newswire)", "https://docs.alpaca.markets/docs/news-api", 1.0),
    ("prnewswire", "company press release", "PR Newswire public RSS", "https://www.prnewswire.com/rss/", 1.0),
    ("globenewswire", "company press release", "GlobeNewswire public-company RSS", "https://www.globenewswire.com/rss/list", 1.0),
    ("businesswire", "company press release", "Business Wire public RSS", "https://www.businesswire.com/", 1.0),
    ("federal_reserve", "economic", "Federal Reserve press releases (FOMC statements)", "https://www.federalreserve.gov/feeds/", 1.2),
    ("bls", "economic", "U.S. Bureau of Labor Statistics releases (CPI, jobs)", "https://www.bls.gov/feed/", 1.2),
    ("bea", "economic", "U.S. Bureau of Economic Analysis releases (GDP, PCE)", "https://www.bea.gov/news/", 1.2),
]


def ensure_sources() -> None:
    now = db.iso()
    for name, kind, desc, url, w in SOURCE_REGISTRY:
        db.execute(
            "INSERT INTO sources(name,kind,description,url,base_weight,trust_weight,enabled,updated_at)"
            " VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(name) DO NOTHING",
            (name, kind, desc, url, w, w, now),
        )


def trust_of(source: str) -> float:
    row = db.one("SELECT trust_weight FROM sources WHERE name=?", (source,))
    return float(row["trust_weight"]) if row else 1.0


@dataclass
class NewsItem:
    source: str
    url: str
    headline: str
    published_at: datetime
    summary: str = ""
    tickers: list[str] = field(default_factory=list)
    event_type: str = "unclassified"

    @property
    def raw_text_hash(self) -> str:
        # dedupe on normalized headline + tickers (same story from two feeds collapses)
        norm = re.sub(r"[^a-z0-9 ]", "", self.headline.lower())
        norm = re.sub(r"\s+", " ", norm).strip()
        return sha256(norm + "|" + ",".join(sorted(self.tickers)))

    @property
    def id(self) -> str:
        return sha256(self.source + "|" + self.url + "|" + self.headline)[:16]


def store(items: list[NewsItem]) -> int:
    """Insert new items; duplicates (same id or same raw_text_hash) are skipped. Returns count inserted."""
    n = 0
    now = db.iso()
    for it in items:
        if not it.url or not it.headline:
            continue
        pub = it.published_at.astimezone(timezone.utc).isoformat(timespec="seconds")
        cur = db.execute(
            "INSERT OR IGNORE INTO news_items(id,source,url,headline,summary,published_at,fetched_at,tickers,event_type,raw_text_hash)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (it.id, it.source, it.url, it.headline[:500], (it.summary or "")[:2000], pub, now,
             db.dumps(sorted(set(t.upper() for t in it.tickers))), it.event_type, it.raw_text_hash),
        )
        n += cur.rowcount or 0
    return n


TICKER_RE = re.compile(
    r"\((?:NYSE American|NYSE Arca|NYSE MKT|NYSE|NASDAQ|Nasdaq(?:GS|GM|CM)?|Nasdaq Global Select|Cboe BZX|CBOE)\s*:\s*([A-Z]{1,5}(?:\.[A-Z])?)\)",
    re.IGNORECASE,
)


def extract_tickers(text: str) -> list[str]:
    return sorted({m.upper() for m in TICKER_RE.findall(text or "")})
