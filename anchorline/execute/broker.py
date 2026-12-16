"""Alpaca REST client with a hard paper-only guard.

Only https://paper-api.alpaca.markets is ever used for trading. The guard runs
in the constructor, so no code path can reach a live account.
"""
from __future__ import annotations

from datetime import date
from typing import Any

import requests

from ..settings import ALPACA_DATA_URL, PaperOnlyViolation, assert_paper_url, get_settings
from ..util import log, retry


class AlpacaError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"Alpaca HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class Broker:
    def __init__(self, base_url: str | None = None, key: str | None = None, secret: str | None = None):
        s = get_settings()
        self.base_url = assert_paper_url(base_url or s.alpaca_base_url)
        if "paper-api" not in self.base_url:  # belt and braces
            raise PaperOnlyViolation("not a paper URL")
        self.key = key or s.alpaca_key
        self.secret = secret or s.alpaca_secret
        self.feed = s.alpaca_data_feed
        self.session = requests.Session()
        self.session.headers.update({
            "APCA-API-KEY-ID": self.key,
            "APCA-API-SECRET-KEY": self.secret,
            "Accept": "application/json",
        })

    # ---------- low level ----------
    def _req(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None,
             retry_ok: bool = True) -> Any:
        def go():
            r = self.session.request(method, url, params=params, json=json, timeout=20)
            if r.status_code == 429 or r.status_code >= 500:
                raise AlpacaError(r.status_code, r.text)  # retryable
            if r.status_code >= 400:
                raise _NonRetryable(AlpacaError(r.status_code, r.text))
            if r.status_code == 204 or not r.content:
                return None
            return r.json()

        try:
            if retry_ok:
                return retry(go, attempts=4, base=1.0, retry_on=(AlpacaError, requests.RequestException),
                             what=f"alpaca {method} {url.split('.markets')[-1]}")
            return go()
        except _NonRetryable as e:
            raise e.inner

    def _t(self, path: str) -> str:
        return f"{self.base_url}/v2{path}"

    # ---------- trading API ----------
    def account(self) -> dict:
        return self._req("GET", self._t("/account"))

    def clock(self) -> dict:
        return self._req("GET", self._t("/clock"))

    def calendar(self, start: date | str, end: date | str) -> list[dict]:
        return self._req("GET", self._t("/calendar"), params={"start": str(start), "end": str(end)})

    def positions(self) -> list[dict]:
        return self._req("GET", self._t("/positions"))

    def asset(self, symbol: str) -> dict | None:
        try:
            return self._req("GET", self._t(f"/assets/{symbol}"), retry_ok=False)
        except AlpacaError as e:
            if e.status in (404, 422):
                return None
            raise

    def list_orders(self, status: str = "all", limit: int = 500, after: str | None = None) -> list[dict]:
        params = {"status": status, "limit": limit, "direction": "desc"}
        if after:
            params["after"] = after
        return self._req("GET", self._t("/orders"), params=params)

    def get_order(self, order_id: str) -> dict:
        return self._req("GET", self._t(f"/orders/{order_id}"))

    def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        try:
            return self._req("GET", self._t("/orders:by_client_order_id"),
                             params={"client_order_id": client_order_id}, retry_ok=False)
        except AlpacaError as e:
            if e.status == 404:
                return None
            raise

    def submit_order(self, *, symbol: str, qty: int, side: str, order_type: str, client_order_id: str,
                     limit_price: float | None = None, time_in_force: str = "day") -> dict:
        if side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        if qty <= 0 or int(qty) != qty:
            raise ValueError("qty must be a positive whole number")
        body: dict[str, Any] = {
            "symbol": symbol, "qty": str(int(qty)), "side": side, "type": order_type,
            "time_in_force": time_in_force, "client_order_id": client_order_id,
        }
        if order_type == "limit":
            if not limit_price or limit_price <= 0:
                raise ValueError("limit order needs a limit price")
            body["limit_price"] = f"{limit_price:.2f}" if limit_price >= 1 else f"{limit_price:.4f}"
        try:
            # no automatic retry on submit: idempotency is handled via client_order_id lookup
            return self._req("POST", self._t("/orders"), json=body, retry_ok=False)
        except AlpacaError as e:
            if e.status == 422 and "client_order_id" in e.body.lower():
                existing = self.get_order_by_client_id(client_order_id)
                if existing:
                    log.info("order %s already exists, reusing", client_order_id)
                    return existing
            raise
        except requests.RequestException:
            existing = self.get_order_by_client_id(client_order_id)
            if existing:
                return existing
            raise

    def cancel_order(self, order_id: str) -> None:
        try:
            self._req("DELETE", self._t(f"/orders/{order_id}"), retry_ok=False)
        except AlpacaError as e:
            if e.status not in (404, 422):
                raise

    # ---------- market data ----------
    def snapshot(self, symbol: str) -> dict | None:
        try:
            return self._req("GET", f"{ALPACA_DATA_URL}/v2/stocks/{symbol}/snapshot", params={"feed": self.feed})
        except AlpacaError as e:
            if e.status in (400, 404, 422):
                return None
            raise

    def snapshots(self, symbols: list[str]) -> dict:
        if not symbols:
            return {}
        return self._req("GET", f"{ALPACA_DATA_URL}/v2/stocks/snapshots",
                         params={"symbols": ",".join(sorted(set(symbols))), "feed": self.feed}) or {}

    def bars(self, symbol: str, start: str, end: str | None = None, timeframe: str = "1Day") -> list[dict]:
        params = {"timeframe": timeframe, "start": start, "feed": self.feed, "limit": 1000, "adjustment": "raw"}
        if end:
            params["end"] = end
        data = self._req("GET", f"{ALPACA_DATA_URL}/v2/stocks/{symbol}/bars", params=params) or {}
        return data.get("bars") or []

    def news(self, *, start: str, end: str | None = None, limit: int = 50, page_token: str | None = None,
             symbols: str | None = None) -> dict:
        params: dict[str, Any] = {"start": start, "limit": limit, "sort": "desc", "include_content": "false"}
        if end:
            params["end"] = end
        if page_token:
            params["page_token"] = page_token
        if symbols:
            params["symbols"] = symbols
        return self._req("GET", f"{ALPACA_DATA_URL}/v1beta1/news", params=params) or {}


class _NonRetryable(Exception):
    def __init__(self, inner: AlpacaError):
        super().__init__(str(inner))
        self.inner = inner


def last_price(snap: dict | None) -> float | None:
    if not snap:
        return None
    for path in (("latestTrade", "p"), ("minuteBar", "c"), ("dailyBar", "c"), ("prevDailyBar", "c")):
        v = (snap.get(path[0]) or {}).get(path[1])
        if v:
            return float(v)
    return None


def quote(snap: dict | None) -> tuple[float | None, float | None]:
    q = (snap or {}).get("latestQuote") or {}
    bid = float(q["bp"]) if q.get("bp") else None
    ask = float(q["ap"]) if q.get("ap") else None
    return bid, ask


_broker: Broker | None = None


def get_broker() -> Broker:
    global _broker
    if _broker is None:
        _broker = Broker()
    return _broker
