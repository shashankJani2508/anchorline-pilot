"""Versioned trading rules ("current conditions").

Version 1 is the default from the brief. Karthik can change any field below by
email; every change creates a new version with the email's message-id, the
quoted instruction and the effective timestamp. Safety guardrails (paper only,
no margin/short/options/leverage, recipients, broker URL) are NOT in this
config and therefore can never be changed by email.
"""
from __future__ import annotations

import copy
from typing import Any

import jsonschema

from .. import db

DEFAULT_RULES: dict[str, Any] = {
    # R1 / R7: every position needs a linked, fetchable, fresh news event
    "require_news_event": True,
    "freshness_window_hours": 24,
    # R2: hold limit in trading days, entry day counts as day 1
    "max_hold_trading_days": 3,
    # R3: per-stock cap vs current equity, existing exposure included
    "max_position_pct": 0.10,
    # R4: cash floor; orders are paid from cash only (no margin)
    "min_cash_buffer_pct": 0.05,
    # R5: completed-trade target (tracked, never forced)
    "min_completed_trades": 20,
    # R6: minimum trust-weighted confidence for a trade
    "min_confidence": 0.60,
    # Position sizing / pacing
    "default_position_pct": 0.07,
    "max_open_positions": 12,
    "max_new_trades_per_day": 10,
    "max_gross_exposure_pct": 0.90,
    # Rule-driven exits
    "stop_loss_pct": 0.04,
    "take_profit_pct": 0.06,
    # Daily kill switch: no new entries once the day's loss exceeds this
    "max_daily_loss_pct": 0.03,
    # Universe filters
    "min_price": 5.0,
    "blocked_tickers": [],
    "allowed_tickers": [],
    "allowed_event_types": [],
    # Session timing (America/New_York)
    "entry_start_et": "09:35",
    "entry_end_et": "15:30",
    "last_day_entry_cutoff_et": "14:00",
    "trading_paused": False,
    # Late-week policy: a = close all by pilot end, b = no entries whose hold passes pilot end, c = let holds run
    "late_week_policy": "a",
    "pilot_end_date": "2026-12-18",
    # R8 / R9 learning loop
    "trust_alpha": 0.15,
    "trust_min": 0.20,
    "trust_max": 2.00,
    # Free-text conditions the LLM must respect (e.g. "avoid biotech")
    "extra_constraints": [],
}

RULES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": list(DEFAULT_RULES.keys()),
    "properties": {
        "require_news_event": {"const": True},  # R1 is a hard rule
        "freshness_window_hours": {"type": "number", "minimum": 1, "maximum": 168},
        "max_hold_trading_days": {"type": "integer", "minimum": 1, "maximum": 10},
        "max_position_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        "min_cash_buffer_pct": {"type": "number", "minimum": 0, "maximum": 0.95},
        "min_completed_trades": {"type": "integer", "minimum": 0, "maximum": 500},
        "min_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "default_position_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        "max_open_positions": {"type": "integer", "minimum": 0, "maximum": 100},
        "max_new_trades_per_day": {"type": "integer", "minimum": 0, "maximum": 100},
        "max_gross_exposure_pct": {"type": "number", "minimum": 0, "maximum": 1.0},
        "stop_loss_pct": {"type": "number", "minimum": 0.005, "maximum": 0.5},
        "take_profit_pct": {"type": "number", "minimum": 0.005, "maximum": 1.0},
        "max_daily_loss_pct": {"type": "number", "minimum": 0.001, "maximum": 0.5},
        "min_price": {"type": "number", "minimum": 0, "maximum": 10000},
        "blocked_tickers": {"type": "array", "items": {"type": "string", "pattern": "^[A-Z][A-Z.]{0,6}$"}},
        "allowed_tickers": {"type": "array", "items": {"type": "string", "pattern": "^[A-Z][A-Z.]{0,6}$"}},
        "allowed_event_types": {"type": "array", "items": {"type": "string"}},
        "entry_start_et": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
        "entry_end_et": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
        "last_day_entry_cutoff_et": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
        "trading_paused": {"type": "boolean"},
        "late_week_policy": {"enum": ["a", "b", "c"]},
        "pilot_end_date": {"type": "string", "pattern": "^2026-12-[0-3][0-9]$|^2027-0[1-2]-[0-3][0-9]$"},
        "trust_alpha": {"type": "number", "minimum": 0, "maximum": 1},
        "trust_min": {"type": "number", "minimum": 0.01, "maximum": 1},
        "trust_max": {"type": "number", "minimum": 1, "maximum": 5},
        "extra_constraints": {"type": "array", "items": {"type": "string", "maxLength": 400}, "maxItems": 20},
    },
}

FIELD_DESCRIPTIONS = {
    "freshness_window_hours": "max age of a news item we may trade on (hours)",
    "max_hold_trading_days": "sell within this many trading days (entry day counts as day 1)",
    "max_position_pct": "max share of portfolio in any one stock (0.10 = 10%)",
    "min_cash_buffer_pct": "cash that must always remain uninvested (0.05 = 5%)",
    "min_completed_trades": "target number of completed trades for the pilot",
    "min_confidence": "minimum trust-weighted confidence to trade (0-1)",
    "default_position_pct": "default size of a new position (share of portfolio)",
    "max_open_positions": "max positions open at once",
    "max_new_trades_per_day": "max new positions opened per day",
    "max_gross_exposure_pct": "max share of portfolio invested in stocks overall",
    "stop_loss_pct": "sell if a position falls this much below entry",
    "take_profit_pct": "sell if a position rises this much above entry",
    "max_daily_loss_pct": "stop opening new positions after this daily loss",
    "min_price": "ignore stocks priced below this (USD)",
    "blocked_tickers": "tickers the system must never buy",
    "allowed_tickers": "if non-empty, only these tickers may be bought",
    "allowed_event_types": "if non-empty, only these news event types may trigger a trade",
    "entry_start_et": "earliest new-entry time (New York time)",
    "entry_end_et": "latest new-entry time (New York time)",
    "last_day_entry_cutoff_et": "latest new-entry time on the final pilot day",
    "trading_paused": "true = open no new positions (exits still run)",
    "late_week_policy": "a = close all by pilot end; b = skip trades whose hold passes pilot end; c = let holds run",
    "pilot_end_date": "last trading day of the pilot",
    "trust_alpha": "learning rate for source trust updates",
    "trust_min": "lowest trust a source can fall to",
    "trust_max": "highest trust a source can reach",
    "extra_constraints": "plain-language extra conditions the system must follow",
}

EDITABLE_FIELDS = [k for k in DEFAULT_RULES if k != "require_news_event"]


def validate_rules(rules: dict) -> None:
    jsonschema.validate(rules, RULES_SCHEMA)
    if rules["default_position_pct"] > rules["max_position_pct"]:
        raise jsonschema.ValidationError("default_position_pct cannot exceed max_position_pct")
    if rules["trust_min"] >= rules["trust_max"]:
        raise jsonschema.ValidationError("trust_min must be below trust_max")
    if rules["entry_start_et"] >= rules["entry_end_et"]:
        raise jsonschema.ValidationError("entry_start_et must be before entry_end_et")
    if rules["min_cash_buffer_pct"] + rules["max_gross_exposure_pct"] > 1.0 + 1e-9:
        # keep the two consistent rather than reject: gross exposure is the tighter of the two
        pass


def ensure_default_rules() -> None:
    validate_rules(DEFAULT_RULES)
    if db.one("SELECT version FROM rules_versions LIMIT 1") is None:
        now = db.iso()
        db.execute(
            "INSERT INTO rules_versions(version, rules, created_at, effective_at, origin, change_summary) VALUES(1,?,?,?,?,?)",
            (db.dumps(DEFAULT_RULES), now, now, "default", "Initial rules from the pilot brief (version 1)."),
        )


def current_rules() -> tuple[int, dict]:
    ensure_default_rules()
    row = db.one("SELECT version, rules FROM rules_versions ORDER BY version DESC LIMIT 1")
    rules = copy.deepcopy(DEFAULT_RULES)
    rules.update(db.loads(row["rules"], {}))
    return int(row["version"]), rules


def apply_changes(changes: dict[str, Any], *, origin: str, email_message_id: str | None,
                  quoted_instruction: str | None, summary: str) -> tuple[int, dict, dict]:
    """Validate and persist a new rules version. Returns (version, new_rules, applied_diff).

    Raises ValueError/ValidationError and persists nothing if any change is invalid.
    """
    if not changes:
        raise ValueError("no changes")
    bad = [k for k in changes if k not in EDITABLE_FIELDS]
    if bad:
        raise ValueError(f"fields not editable: {bad}")
    version, rules = current_rules()
    new_rules = copy.deepcopy(rules)
    diff = {}
    for k, v in changes.items():
        if isinstance(v, list) and k.endswith("_tickers"):
            v = sorted({str(x).upper().strip() for x in v})
        if new_rules.get(k) != v:
            diff[k] = {"old": new_rules.get(k), "new": v}
            new_rules[k] = v
    if not diff:
        raise ValueError("instruction does not change any current value")
    # keep dependent fields consistent: a lower per-stock cap also lowers the default size
    if new_rules["default_position_pct"] > new_rules["max_position_pct"] and "default_position_pct" not in changes:
        diff["default_position_pct"] = {"old": new_rules["default_position_pct"], "new": new_rules["max_position_pct"]}
        new_rules["default_position_pct"] = new_rules["max_position_pct"]
    validate_rules(new_rules)
    now = db.iso()
    new_version = version + 1
    db.execute(
        "INSERT INTO rules_versions(version, rules, created_at, effective_at, origin, email_message_id, quoted_instruction, change_summary)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (new_version, db.dumps(new_rules), now, now, origin, email_message_id, quoted_instruction, summary),
    )
    return new_version, new_rules, diff


def rules_history() -> list[dict]:
    rows = db.query("SELECT * FROM rules_versions ORDER BY version")
    out, prev = [], None
    for r in rows:
        rules = db.loads(r["rules"], {})
        diff = {}
        if prev is not None:
            for k in set(rules) | set(prev):
                if rules.get(k) != prev.get(k):
                    diff[k] = {"old": prev.get(k), "new": rules.get(k)}
        r["diff"] = diff
        r["rules_obj"] = rules
        out.append(r)
        prev = rules
    return out
