"""Alpaca News API (Benzinga newswire), included with the free Alpaca data API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..execute.broker import get_broker
from .base import NewsItem


def fetch(since: datetime, max_pages: int = 6) -> list[NewsItem]:
    b = get_broker()
    start = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items: list[NewsItem] = []
    token = None
    for _ in range(max_pages):
        data = b.news(start=start, limit=50, page_token=token)
        for n in data.get("news", []):
            url = n.get("url") or ""
            if not url:
                continue
            try:
                pub = datetime.fromisoformat(n["created_at"].replace("Z", "+00:00"))
            except Exception:
                pub = datetime.now(timezone.utc)
            items.append(NewsItem(
                source="alpaca_news",
                url=url,
                headline=n.get("headline", ""),
                summary=(n.get("summary") or "")[:1500],
                published_at=pub,
                tickers=[s for s in (n.get("symbols") or []) if s.isalpha() or "." in s][:8],
            ))
        token = data.get("next_page_token")
        if not token:
            break
    return items


def default_since() -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=18)
