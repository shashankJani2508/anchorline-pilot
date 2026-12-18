"""SQLite persistence (on a persistent volume in production)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable

from .settings import ET, get_settings

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_conn_path: str | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS sources (
  name TEXT PRIMARY KEY, kind TEXT, description TEXT, url TEXT,
  base_weight REAL, trust_weight REAL, enabled INTEGER DEFAULT 1, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS source_weight_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, ts TEXT, old_weight REAL, new_weight REAL,
  trade_id INTEGER, score INTEGER, reason TEXT
);

CREATE TABLE IF NOT EXISTS news_items (
  id TEXT PRIMARY KEY, source TEXT, url TEXT, headline TEXT, summary TEXT,
  published_at TEXT, fetched_at TEXT, tickers TEXT, event_type TEXT, raw_text_hash TEXT UNIQUE,
  url_status INTEGER, url_checked_at TEXT,
  classified INTEGER DEFAULT 0, sentiment REAL, materiality REAL, direction TEXT,
  llm_summary TEXT, classification TEXT
);
CREATE INDEX IF NOT EXISTS ix_news_pub ON news_items(published_at);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, news_id TEXT, ticker TEXT, direction TEXT,
  sentiment REAL, materiality REAL, trust_weight REAL, score REAL, created_at TEXT,
  UNIQUE(news_id, ticker)
);

CREATE TABLE IF NOT EXISTS scan_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, date_et TEXT, kind TEXT, candidates INTEGER,
  proposals INTEGER, approved INTEGER, rejected INTEGER, summary TEXT, rules_version INTEGER
);

CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, scan_id INTEGER, created_at TEXT, ticker TEXT, side TEXT,
  thesis TEXT, news_event_ids TEXT, expected_horizon_days INTEGER, confidence REAL,
  weighted_confidence REAL, size_pct REAL, invalidation TEXT, rules_version INTEGER, status TEXT,
  source_trust TEXT
);
CREATE TABLE IF NOT EXISTS risk_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id INTEGER, created_at TEXT, approved INTEGER,
  reasons TEXT, checks TEXT, qty INTEGER, limit_price REAL
);

CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, status TEXT, proposal_id INTEGER UNIQUE,
  qty INTEGER, entry_price REAL, entry_at TEXT, entry_session TEXT,
  planned_exit_session TEXT, deadline_session TEXT,
  exit_price REAL, exit_at TEXT, exit_reason TEXT,
  reason TEXT, invalidation TEXT, news_event_ids TEXT, news_urls TEXT, sources TEXT,
  source_trust_at_decision TEXT, rules_version INTEGER, confidence REAL,
  spy_entry REAL, spy_exit REAL, pnl REAL, pnl_pct REAL, spy_ret REAL, excess_ret REAL,
  score INTEGER, learned INTEGER DEFAULT 0, created_at TEXT, reported_open INTEGER DEFAULT 0,
  reported_close INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT UNIQUE, alpaca_id TEXT, trade_id INTEGER,
  purpose TEXT, symbol TEXT, side TEXT, qty INTEGER, order_type TEXT, limit_price REAL, status TEXT,
  submitted_at TEXT, filled_qty REAL, filled_avg_price REAL, filled_at TEXT, updated_at TEXT, raw TEXT
);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER UNIQUE, alpaca_order_id TEXT, symbol TEXT,
  side TEXT, qty REAL, price REAL, ts TEXT
);

CREATE TABLE IF NOT EXISTS positions_snapshot (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, symbol TEXT, qty REAL, avg_entry REAL,
  market_value REAL, unrealized_pl REAL
);
CREATE TABLE IF NOT EXISTS portfolio_snapshot (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, date_et TEXT, equity REAL, cash REAL,
  buying_power REAL, long_market_value REAL, spy_price REAL, max_position_pct REAL, kind TEXT
);

CREATE TABLE IF NOT EXISTS rules_versions (
  version INTEGER PRIMARY KEY, rules TEXT, created_at TEXT, effective_at TEXT, origin TEXT,
  email_message_id TEXT, quoted_instruction TEXT, change_summary TEXT
);

CREATE TABLE IF NOT EXISTS emails (
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE, direction TEXT, from_addr TEXT,
  to_addr TEXT, subject TEXT, received_at TEXT, body TEXT, category TEXT, action TEXT,
  reply_status TEXT, processed_at TEXT, notes TEXT, rules_version_after INTEGER
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE, to_addr TEXT, raw TEXT, created_at TEXT,
  status TEXT, attempts INTEGER DEFAULT 0, sent_at TEXT, error TEXT
);

CREATE TABLE IF NOT EXISTS costs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, date_et TEXT, kind TEXT, model TEXT, purpose TEXT,
  input_tokens INTEGER, output_tokens INTEGER, usd REAL, UNIQUE(kind, date_et, purpose, ts)
);

CREATE TABLE IF NOT EXISTS job_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT, run_key TEXT, started_at TEXT, finished_at TEXT,
  status TEXT, attempts INTEGER, detail TEXT, UNIQUE(job, run_key)
);

CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, report_date TEXT UNIQUE, sent_at TEXT, subject TEXT,
  body TEXT, status TEXT
);

CREATE TABLE IF NOT EXISTS link_checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, url TEXT, status INTEGER, ok INTEGER
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="seconds")


def today_et() -> str:
    return utcnow().astimezone(ET).date().isoformat()


def connect(path: str | None = None) -> sqlite3.Connection:
    global _conn, _conn_path
    path = path or get_settings().db_path
    with _lock:
        if _conn is not None and _conn_path == path:
            return _conn
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        _conn, _conn_path = conn, path
        return conn


def reset_for_tests(path: str = ":memory:") -> sqlite3.Connection:
    global _conn, _conn_path
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
        _conn, _conn_path = None, None
    return connect(path)


def execute(sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
    with _lock:
        return connect().execute(sql, tuple(params))


def query(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in connect().execute(sql, tuple(params)).fetchall()]


def one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


@contextmanager
def transaction():
    with _lock:
        conn = connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def kv_get(key: str, default: str | None = None) -> str | None:
    row = one("SELECT value FROM kv WHERE key=?", (key,))
    return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def loads(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default
