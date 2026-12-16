"""Small shared helpers: retries with backoff, HTTP fetch, URL checks, logging."""
from __future__ import annotations

import hashlib
import logging
import random
import time
from typing import Callable, TypeVar

import requests

from . import db

log = logging.getLogger("anchorline")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

T = TypeVar("T")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 AnchorlinePilot/1.0"
)


def retry(fn: Callable[[], T], *, attempts: int = 4, base: float = 1.0, max_sleep: float = 30.0,
          retry_on: tuple[type[BaseException], ...] = (Exception,), what: str = "call") -> T:
    """Run fn with exponential backoff + jitter."""
    last: BaseException | None = None
    for i in range(attempts):
        try:
            return fn()
        except retry_on as e:  # type: ignore[misc]
            last = e
            if i == attempts - 1:
                break
            sleep = min(max_sleep, base * (2 ** i)) + random.uniform(0, 0.5)
            log.warning("%s failed (%s), retry %d/%d in %.1fs", what, e, i + 1, attempts - 1, sleep)
            time.sleep(sleep)
    assert last is not None
    raise last


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def http_get(url: str, *, headers: dict | None = None, timeout: float = 15, params: dict | None = None) -> requests.Response:
    h = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    return requests.get(url, headers=h, timeout=timeout, params=params, allow_redirects=True)


def check_url(url: str, *, user_agent: str | None = None, cache_minutes: int = 360) -> int:
    """Return the final HTTP status of a URL (0 on network error). Cached in news_items/link_checks."""
    if not url or not url.startswith(("http://", "https://")):
        return 0
    recent = db.one(
        "SELECT status, ts FROM link_checks WHERE url=? ORDER BY id DESC LIMIT 1", (url,)
    )
    if recent and recent["status"] == 200:
        from datetime import datetime, timedelta, timezone
        try:
            ts = datetime.fromisoformat(recent["ts"])
            if datetime.now(timezone.utc) - ts < timedelta(minutes=cache_minutes):
                return 200
        except Exception:
            pass
    headers = {"User-Agent": user_agent} if user_agent else {}
    status = 0
    try:
        r = http_get(url, headers=headers, timeout=15)
        status = r.status_code
        if status in (403, 405, 429) and not user_agent:
            # some sites reject unknown agents; retry once with a plain browser UA
            r = requests.get(url, headers={"User-Agent": BROWSER_UA.split(" AnchorlinePilot")[0]},
                             timeout=15, allow_redirects=True)
            status = r.status_code
    except Exception as e:  # network error
        log.info("url check failed for %s: %s", url, e)
        status = 0
    db.execute("INSERT INTO link_checks(ts,url,status,ok) VALUES(?,?,?,?)", (db.iso(), url, status, int(status == 200)))
    return status
