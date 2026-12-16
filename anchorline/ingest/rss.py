"""Company press-release wires and economic releases via public RSS feeds."""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timezone

import feedparser

from ..util import http_get, log
from .base import NewsItem, extract_tickers

WIRE_FEEDS = {
    "prnewswire": ["https://www.prnewswire.com/rss/news-releases-list.rss"],
    "globenewswire": [
        "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
    ],
    "businesswire": ["https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeGVtRWA=="],
}

MACRO_FEEDS = {
    "federal_reserve": ["https://www.federalreserve.gov/feeds/press_all.xml"],
    "bls": ["https://www.bls.gov/feed/bls_latest.rss"],
    "bea": ["https://apps.bea.gov/rss/rss.xml"],
}


def _parse(source: str, url: str, *, macro: bool) -> list[NewsItem]:
    try:
        r = http_get(url, timeout=20)
        if r.status_code != 200:
            log.info("feed %s returned %s", url, r.status_code)
            return []
        feed = feedparser.parse(r.content)
    except Exception as e:
        log.info("feed %s failed: %s", url, e)
        return []
    out: list[NewsItem] = []
    for e in feed.entries[:100]:
        link = e.get("link") or ""
        title = (e.get("title") or "").strip()
        summary = re.sub(r"<[^>]+>", " ", e.get("summary", "") or "")
        summary = re.sub(r"\s+", " ", summary).strip()
        t = e.get("published_parsed") or e.get("updated_parsed")
        pub = datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc) if t else datetime.now(timezone.utc)
        tickers = [] if macro else extract_tickers(f"{title} {summary}")
        if not macro and not tickers:
            continue  # only listed-company releases are tradable
        out.append(NewsItem(
            source=source, url=link, headline=title, summary=summary[:1500], published_at=pub,
            tickers=tickers, event_type="macro_release" if macro else "press_release",
        ))
    return out


def fetch_wires() -> list[NewsItem]:
    items: list[NewsItem] = []
    for source, urls in WIRE_FEEDS.items():
        for u in urls:
            items.extend(_parse(source, u, macro=False))
    return items


def fetch_macro() -> list[NewsItem]:
    items: list[NewsItem] = []
    for source, urls in MACRO_FEEDS.items():
        for u in urls:
            items.extend(_parse(source, u, macro=True))
    return items
