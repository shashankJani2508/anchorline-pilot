"""Market clock and calendar, sourced from Alpaca (no hard-coded session times)."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

from . import db
from .settings import ET, IST, get_settings

_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


def sessions(start: str = "2026-11-01", end: str = "2027-01-31") -> list[dict]:
    """Trading sessions from Alpaca's calendar: [{date, open, close}] with ET datetimes."""
    from .execute.broker import get_broker

    def load():
        rows = get_broker().calendar(start, end)
        out = []
        for r in rows:
            d = r["date"]
            o = datetime.fromisoformat(f"{d}T{r['open']}").replace(tzinfo=ET)
            c = datetime.fromisoformat(f"{d}T{r['close']}").replace(tzinfo=ET)
            out.append({"date": d, "open": o, "close": c})
        db.kv_set("calendar_cache", db.dumps([{"date": x["date"], "open": x["open"].isoformat(),
                                                "close": x["close"].isoformat()} for x in out]))
        return out

    try:
        return _cached(f"cal:{start}:{end}", 3600, load)
    except Exception:
        cached = db.loads(db.kv_get("calendar_cache"), [])
        if cached:
            return [{"date": x["date"], "open": datetime.fromisoformat(x["open"]),
                     "close": datetime.fromisoformat(x["close"])} for x in cached]
        raise


def session_dates() -> list[str]:
    return [s["date"] for s in sessions()]


def session_for(d: str) -> dict | None:
    for s in sessions():
        if s["date"] == d:
            return s
    return None


def clock() -> dict:
    from .execute.broker import get_broker
    return _cached("clock", 20, lambda: get_broker().clock())


def now_et() -> datetime:
    return datetime.now(ET)


def is_trading_day(d: str | None = None) -> bool:
    return session_for(d or now_et().date().isoformat()) is not None


def is_open_now() -> bool:
    try:
        return bool(clock().get("is_open"))
    except Exception:
        s = session_for(now_et().date().isoformat())
        n = now_et()
        return bool(s and s["open"] <= n < s["close"])


def minutes_to_close() -> float | None:
    s = session_for(now_et().date().isoformat())
    if not s:
        return None
    return (s["close"] - now_et()).total_seconds() / 60.0


def pilot_sessions() -> list[str]:
    st = get_settings()
    return [d for d in session_dates() if st.pilot_start <= d <= st.pilot_end]


def pilot_day_number(d: str) -> tuple[int, int]:
    ps = pilot_sessions()
    total = len(ps) or 5
    if d in ps:
        return ps.index(d) + 1, total
    if ps and d > ps[-1]:
        return total, total
    # before/between sessions: count sessions already started
    n = len([x for x in ps if x <= d])
    return max(n, 0), total


def previous_session(d: str) -> str | None:
    ds = [x for x in session_dates() if x < d]
    return ds[-1] if ds else None


def fmt_both(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    return f"{dt.astimezone(ET).strftime('%d %b %H:%M')} ET / {dt.astimezone(IST).strftime('%d %b %H:%M')} IST"


def date_both(d: date | None = None) -> str:
    n = datetime.now(ET) if d is None else datetime.combine(d, datetime.min.time(), ET) + timedelta(hours=8)
    return f"{n.strftime('%a %d %b %Y')} (ET) / {n.astimezone(IST).strftime('%a %d %b %Y, %H:%M')} IST"
