from datetime import datetime, timedelta

import pytest

from anchorline.config.rules import DEFAULT_RULES
from anchorline.positions.holds import (apply_late_week_policy, deadline_session, planned_exit_session,
                                        trading_days_held)
from anchorline.risk.gate import Context, NewsRef, Proposal, evaluate
from anchorline.settings import ET, PaperOnlyViolation, assert_paper_url

SESSIONS = ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
            "2026-12-21", "2026-12-22", "2026-12-23"]
NOW = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
ASSET = {"tradable": True, "status": "active", "class": "us_equity", "exchange": "NASDAQ"}


def rules(**kw):
    r = dict(DEFAULT_RULES)
    r.update(kw)
    return r


def news(**kw):
    d = dict(id="n1", source="sec_edgar", url="https://www.sec.gov/x", url_status=200,
             published_at=NOW - timedelta(hours=2), event_type="earnings")
    d.update(kw)
    return NewsRef(**d)


def proposal(**kw):
    d = dict(ticker="ABC", side="buy", thesis="Beat and raise", news_event_ids=["n1"], expected_horizon_days=2,
             confidence=0.8, weighted_confidence=0.8, size_pct=0.07, invalidation="guidance cut")
    d.update(kw)
    return Proposal(**d)


def ctx(**kw):
    d = dict(now_et=NOW, today="2026-12-15", sessions=SESSIONS, equity=100_000, cash=100_000, price=50.0, ask=50.0,
             asset=ASSET, news=[news()])
    d.update(kw)
    return Context(**d)


def test_happy_path_approved_and_sized():
    r = evaluate(proposal(), ctx(), rules())
    assert r.approved, r.reasons
    assert r.qty == int(7000 // r.limit_price)
    assert r.limit_price == pytest.approx(50.15)


# ---------- R3: 10% cap ----------
def test_cap_limits_size_even_if_llm_asks_for_more():
    r = evaluate(proposal(size_pct=0.9), ctx(), rules())
    assert r.approved
    assert r.qty * r.limit_price <= 10_000 + 0.01


def test_cap_includes_existing_exposure_and_never_tops_up():
    c = ctx(position_value={"ABC": 9_500.0}, position_qty={"ABC": 190})
    r = evaluate(proposal(size_pct=0.10), c, rules())
    assert not r.approved  # already held: no top-ups
    assert "not_already_held" in " ".join(r.reasons)
    # sizing counted the existing $9,500: total exposure stays within the $10,000 cap
    assert r.checks["R3_position_cap"]["pass"]
    assert "$10,000" in r.checks["R3_position_cap"]["detail"]


def test_cap_change_by_rules_is_respected():
    r = evaluate(proposal(size_pct=0.07), ctx(), rules(max_position_pct=0.05, default_position_pct=0.05))
    assert r.approved and r.qty * r.limit_price <= 5_000.01


# ---------- R4: cash buffer / no margin ----------
def test_cash_buffer_kept():
    r = evaluate(proposal(size_pct=0.10), ctx(cash=8_000), rules())
    # 8000 - 5% of 100k buffer = 3000 usable
    assert r.approved and r.qty * r.limit_price <= 3_000.01


def test_no_margin_even_with_buying_power():
    # cash below the buffer: Alpaca might offer margin buying power, the gate uses cash only
    r = evaluate(proposal(), ctx(cash=4_000), rules())
    assert not r.approved
    assert any("qty_at_least_one" in x or "R4" in x for x in r.reasons)


def test_buying_power_checked():
    r = evaluate(proposal(), ctx(buying_power=1_000), rules())
    assert not r.approved and any("R4_buying_power" in x for x in r.reasons)


def test_pending_orders_reserve_cash():
    r = evaluate(proposal(), ctx(cash=20_000, pending_buy_notional=14_000), rules())
    assert r.approved and r.qty * r.limit_price <= 1_000.01


# ---------- no shorting ----------
def test_sell_to_open_rejected():
    r = evaluate(proposal(side="sell"), ctx(), rules())
    assert not r.approved and any("no_short" in x for x in r.reasons)


def test_existing_short_blocks_trading():
    r = evaluate(proposal(), ctx(position_qty={"XYZ": -5}), rules())
    assert not r.approved


# ---------- R1: news ----------
def test_no_news_rejected():
    r = evaluate(proposal(news_event_ids=[]), ctx(news=[]), rules())
    assert not r.approved and any("R1_news_linked" in x for x in r.reasons)


def test_news_link_must_open():
    r = evaluate(proposal(), ctx(news=[news(url_status=404)]), rules())
    assert not r.approved and any("url_opens" in x for x in r.reasons)


def test_stale_news_rejected():
    r = evaluate(proposal(), ctx(news=[news(published_at=NOW - timedelta(hours=30))]), rules())
    assert not r.approved and any("fresh" in x for x in r.reasons)


# ---------- R6 / timing / switches ----------
def test_low_confidence_rejected():
    r = evaluate(proposal(weighted_confidence=0.4), ctx(), rules())
    assert not r.approved and any("R6" in x for x in r.reasons)


def test_outside_entry_window():
    r = evaluate(proposal(), ctx(now_et=datetime(2026, 12, 15, 9, 31, tzinfo=ET)), rules())
    assert not r.approved


def test_paused():
    assert not evaluate(proposal(), ctx(), rules(trading_paused=True)).approved


def test_blocked_ticker():
    assert not evaluate(proposal(), ctx(), rules(blocked_tickers=["ABC"])).approved


def test_horizon_beyond_hold_rejected():
    assert not evaluate(proposal(expected_horizon_days=5), ctx(), rules()).approved


def test_late_week_policy_b_blocks_entries_past_window():
    c = ctx(today="2026-12-17", now_et=datetime(2026, 12, 17, 11, 0, tzinfo=ET), news=[news(published_at=datetime(2026, 12, 17, 9, 0, tzinfo=ET))])
    assert not evaluate(proposal(), c, rules(late_week_policy="b")).approved
    assert evaluate(proposal(), c, rules(late_week_policy="a")).approved


def test_no_entries_after_pilot_end():
    c = ctx(today="2026-12-21", now_et=datetime(2026, 12, 21, 11, 0, tzinfo=ET), news=[news(published_at=datetime(2026, 12, 21, 9, 0, tzinfo=ET))])
    assert not evaluate(proposal(), c, rules()).approved


def test_daily_loss_kill_switch():
    assert not evaluate(proposal(), ctx(daily_pl_pct=-0.05), rules()).approved


def test_untradable_asset():
    assert not evaluate(proposal(), ctx(asset={"tradable": True, "status": "active", "class": "us_equity", "exchange": "OTC"}), rules()).approved


# ---------- R2: hold limit counted in trading days, across a weekend ----------
def test_hold_limit_across_weekend():
    # bought Friday 11 Dec: Fri=1, Mon 14=2, Tue 15=3 -> must be sold by Tue close
    assert deadline_session(SESSIONS, "2026-12-11", 3) == "2026-12-15"
    assert trading_days_held(SESSIONS, "2026-12-11", "2026-12-14") == 2
    assert trading_days_held(SESSIONS, "2026-12-11", "2026-12-15") == 3


def test_planned_exit_never_after_deadline():
    assert planned_exit_session(SESSIONS, "2026-12-11", 1, 3) == "2026-12-14"
    assert planned_exit_session(SESSIONS, "2026-12-11", 3, 3) == "2026-12-15"


def test_late_week_policy_a_caps_deadline():
    dl = deadline_session(SESSIONS, "2026-12-17", 3)
    assert dl == "2026-12-21"
    assert apply_late_week_policy(dl, "2026-12-18", "a") == "2026-12-18"
    assert apply_late_week_policy(dl, "2026-12-18", "c") == "2026-12-21"


# ---------- paper-only guard ----------
def test_paper_guard_accepts_paper():
    assert assert_paper_url("https://paper-api.alpaca.markets/") == "https://paper-api.alpaca.markets"


@pytest.mark.parametrize("url", ["https://api.alpaca.markets", "http://paper-api.alpaca.markets",
                                 "https://paper-api.alpaca.markets.evil.com", ""])
def test_paper_guard_rejects_everything_else(url):
    with pytest.raises(PaperOnlyViolation):
        assert_paper_url(url)


def test_broker_refuses_live_url():
    from anchorline.execute.broker import Broker
    with pytest.raises(PaperOnlyViolation):
        Broker(base_url="https://api.alpaca.markets", key="k", secret="s")
