"""Run every source adapter, deduplicate and store."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import db
from ..util import log
from . import alpaca_news, edgar, rss
from .base import ensure_sources, store


def scan() -> dict:
    ensure_sources()
    last = db.kv_get("last_news_scan")
    since = datetime.fromisoformat(last) - timedelta(minutes=10) if last else alpaca_news.default_since()
    started = datetime.now(timezone.utc)
    counts: dict[str, int] = {}
    errors: dict[str, str] = {}
    adapters = {
        "alpaca_news": lambda: alpaca_news.fetch(since),
        "sec_edgar": edgar.fetch,
        "wires": rss.fetch_wires,
        "macro": rss.fetch_macro,
    }
    for name, fn in adapters.items():
        try:
            items = fn()
            counts[name] = store(items)
        except Exception as e:  # one broken source must not stop the others
            log.warning("source %s failed: %s", name, e)
            errors[name] = str(e)[:200]
    db.kv_set("last_news_scan", started.isoformat())
    log.info("news scan stored %s errors=%s", counts, errors)
    return {"inserted": counts, "errors": errors}
