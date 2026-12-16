"""Deterministic risk gate. The LLM proposes; this plain code approves or rejects.

Nothing here calls an LLM, and no order is placed unless evaluate() approves.
Covers R1 (linked, fetchable, fresh news), R2 (horizon within hold limit and
late-week policy), R3 (per-stock cap incl. existing exposure), R4 (cash buffer,
cash-only, no margin, no shorting) and R6 (confidence threshold), plus the
pacing/universe rules in the rules config.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..positions.holds import deadline_session


@dataclass
class Proposal:
    ticker: str
    side: str
    thesis: str
    news_event_ids: list[str]
    expected_horizon_days: int
    confidence: float
    weighted_confidence: float
    size_pct: float
    invalidation: str = ""


@dataclass
class NewsRef:
    id: str
    source: str
    url: str
    url_status: int
    published_at: datetime
    event_type: str = "other"


@dataclass
class Context:
    now_et: datetime
    today: str
    sessions: list[str]
    equity: float
    cash: float
    buying_power: float | None = None
    pending_buy_notional: float = 0.0
    long_market_value: float = 0.0
    position_value: dict[str, float] = field(default_factory=dict)
    position_qty: dict[str, float] = field(default_factory=dict)
    open_trade_count: int = 0
    new_trades_today: int = 0
    daily_pl_pct: float = 0.0
    price: float | None = None
    ask: float | None = None
    asset: dict | None = None
    news: list[NewsRef] = field(default_factory=list)
    account_blocked: bool = False
    held_or_pending: set[str] = field(default_factory=set)


@dataclass
class GateResult:
    approved: bool
    reasons: list[str]
    checks: dict[str, dict]
    qty: int = 0
    limit_price: float = 0.0
    notional: float = 0.0


def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def marketable_limit(price: float, ask: float | None, slippage: float = 0.003) -> float:
    ref = ask if ask and ask > 0 and (not price or abs(ask - price) / price < 0.05) else price
    return round(ref * (1 + slippage), 2 if ref >= 1 else 4)


def evaluate(p: Proposal, ctx: Context, rules: dict) -> GateResult:
    checks: dict[str, dict] = {}

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks[name] = {"pass": bool(ok), "detail": detail}
        return ok

    sym = p.ticker.upper()

    # ---- R1 / R7: news linkage ----
    check("R1_news_linked", bool(p.news_event_ids) and len(ctx.news) == len(set(p.news_event_ids)),
          f"{len(ctx.news)} linked news item(s)")
    check("R1_news_url_opens", bool(ctx.news) and all(n.url_status == 200 for n in ctx.news),
          ", ".join(f"{n.url} -> {n.url_status}" for n in ctx.news)[:400])
    window = timedelta(hours=float(rules["freshness_window_hours"]))
    stale = [n.id for n in ctx.news if ctx.now_et - n.published_at > window]
    check("R1_news_fresh", bool(ctx.news) and not stale, f"stale: {stale}" if stale else f"within {rules['freshness_window_hours']}h")
    if rules.get("allowed_event_types"):
        check("event_type_allowed", any(n.event_type in rules["allowed_event_types"] for n in ctx.news),
              f"allowed: {rules['allowed_event_types']}")

    # ---- direction: long-only, sells only close existing positions ----
    check("no_short_buy_to_open_only", p.side == "buy",
          "opening orders must be buys; sells only close existing positions" if p.side != "buy" else "buy to open")
    check("account_not_blocked", not ctx.account_blocked, "")
    check("no_existing_short", all(q >= 0 for q in ctx.position_qty.values()), "")

    # ---- switches and universe ----
    check("trading_not_paused", not rules["trading_paused"], "trading_paused" if rules["trading_paused"] else "")
    check("ticker_not_blocked", sym not in rules["blocked_tickers"], "")
    if rules["allowed_tickers"]:
        check("ticker_in_allowed_list", sym in rules["allowed_tickers"], "")
    a = ctx.asset or {}
    tradable = bool(a) and a.get("tradable") and a.get("status") == "active" and a.get("class") == "us_equity" \
        and a.get("exchange") not in ("OTC", None)
    check("asset_tradable_us_equity", bool(tradable), f"{a.get('exchange')} {a.get('class')} tradable={a.get('tradable')}")
    check("min_price", bool(ctx.price) and ctx.price >= rules["min_price"], f"price={ctx.price}")
    already = sym in ctx.held_or_pending or ctx.position_qty.get(sym, 0) > 0
    check("not_already_held", not already, "no top-ups: one open trade per ticker")

    # ---- R6: confidence ----
    check("R6_confidence", p.weighted_confidence >= rules["min_confidence"],
          f"trust-weighted {p.weighted_confidence:.2f} vs min {rules['min_confidence']:.2f}")

    # ---- R2: horizon / hold limit / late-week ----
    check("R2_horizon_within_hold", 1 <= p.expected_horizon_days <= rules["max_hold_trading_days"],
          f"{p.expected_horizon_days}d vs max {rules['max_hold_trading_days']}d")
    pilot_end = rules["pilot_end_date"]
    policy = rules["late_week_policy"]
    if policy in ("a", "b"):
        check("within_pilot_window", ctx.today <= pilot_end, f"today {ctx.today}, pilot ends {pilot_end}")
    if policy == "b" and ctx.today in ctx.sessions:
        dl = deadline_session(ctx.sessions, ctx.today, rules["max_hold_trading_days"])
        check("late_week_policy_b", dl <= pilot_end, f"hold deadline {dl} vs pilot end {pilot_end}")

    # ---- timing ----
    t = (ctx.now_et.hour, ctx.now_et.minute)
    in_window = _hm(rules["entry_start_et"]) <= t <= _hm(rules["entry_end_et"])
    if ctx.today == pilot_end:
        in_window = in_window and t <= _hm(rules["last_day_entry_cutoff_et"])
    check("entry_time_window", in_window, f"{ctx.now_et.strftime('%H:%M')} ET")
    check("is_trading_session", ctx.today in ctx.sessions, "")

    # ---- pacing ----
    check("max_open_positions", ctx.open_trade_count < rules["max_open_positions"],
          f"{ctx.open_trade_count} open vs max {rules['max_open_positions']}")
    check("max_new_trades_per_day", ctx.new_trades_today < rules["max_new_trades_per_day"],
          f"{ctx.new_trades_today} today vs max {rules['max_new_trades_per_day']}")
    check("daily_loss_kill_switch", ctx.daily_pl_pct > -rules["max_daily_loss_pct"],
          f"day P&L {ctx.daily_pl_pct:.2%}")

    # ---- sizing: R3 cap and R4 cash ----
    qty, limit, notional = 0, 0.0, 0.0
    equity = ctx.equity
    if ctx.price and equity > 0:
        limit = marketable_limit(ctx.price, ctx.ask)
        existing = abs(ctx.position_value.get(sym, 0.0))
        cap_value = rules["max_position_pct"] * equity
        target_pct = min(p.size_pct if p.size_pct > 0 else rules["default_position_pct"], rules["max_position_pct"])
        target_value = min(target_pct * equity, cap_value) - existing
        qty = max(0, math.floor(target_value / limit))
        # R4: pay from settled cash only, keep the buffer, count unfilled buy orders
        available_cash = ctx.cash - ctx.pending_buy_notional - rules["min_cash_buffer_pct"] * equity
        qty = min(qty, max(0, math.floor(available_cash / limit)))
        # gross exposure ceiling
        room = rules["max_gross_exposure_pct"] * equity - ctx.long_market_value - ctx.pending_buy_notional
        qty = min(qty, max(0, math.floor(room / limit)))
        notional = qty * limit
        check("R3_position_cap", existing + notional <= cap_value + 0.01,
              f"{sym} exposure after order ${existing + notional:,.0f} vs cap ${cap_value:,.0f} ({rules['max_position_pct']:.0%})")
        cash_after = ctx.cash - ctx.pending_buy_notional - notional
        check("R4_cash_buffer_no_margin", cash_after >= rules["min_cash_buffer_pct"] * equity - 0.01 and notional <= ctx.cash,
              f"cash after ${cash_after:,.0f} vs buffer ${rules['min_cash_buffer_pct'] * equity:,.0f}")
        if ctx.buying_power is not None:
            # cash-account logic: the order must fit BOTH settled cash and Alpaca's buying power
            check("R4_buying_power", notional <= ctx.buying_power,
                  f"order ${notional:,.0f} vs buying power ${ctx.buying_power:,.0f}")
        check("qty_at_least_one", qty >= 1, f"qty={qty} @ {limit}")
    else:
        check("price_available", False, "no price or equity")

    reasons = [f"{k}: {v['detail']}".strip(": ") for k, v in checks.items() if not v["pass"]]
    approved = not reasons
    return GateResult(approved, reasons, checks, qty if approved else 0, limit, notional if approved else 0.0)
