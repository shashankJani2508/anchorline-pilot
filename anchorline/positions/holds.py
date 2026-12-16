"""Hold-limit counting in TRADING days (from Alpaca's market calendar).

Convention (conservative): the entry session counts as trading day 1.
With max_hold_trading_days = 3, a stock bought on Friday must be sold no later
than the close of Tuesday (Fri=1, Mon=2, Tue=3); weekends and holidays do not
count because they are not sessions in the calendar.
"""
from __future__ import annotations


def session_index(sessions: list[str], d: str) -> int:
    """Index of session d, or of the next session after d if d is not a session."""
    for i, s in enumerate(sessions):
        if s >= d:
            return i
    raise ValueError(f"no session on/after {d}")


def deadline_session(sessions: list[str], entry_session: str, max_hold: int) -> str:
    """Last session on which the position may still be held (must be sold by its close)."""
    i = session_index(sessions, entry_session)
    j = min(i + max(1, max_hold) - 1, len(sessions) - 1)
    return sessions[j]


def planned_exit_session(sessions: list[str], entry_session: str, horizon_days: int, max_hold: int) -> str:
    """Session whose morning exit job sells the position (horizon h -> h sessions after entry),
    never later than the hold deadline."""
    i = session_index(sessions, entry_session)
    h = max(1, int(horizon_days))
    j = min(i + h, i + max(1, max_hold) - 1, len(sessions) - 1)
    return sessions[j]


def trading_days_held(sessions: list[str], entry_session: str, today: str) -> int:
    """Trading days the position has been held including the entry day and today."""
    i = session_index(sessions, entry_session)
    j = session_index(sessions, today)
    return j - i + 1


def apply_late_week_policy(deadline: str, pilot_end: str, policy: str) -> str:
    if policy == "a" and deadline > pilot_end:
        return pilot_end
    return deadline


def hold_passes_pilot_end(sessions: list[str], entry_session: str, max_hold: int, pilot_end: str) -> bool:
    return deadline_session(sessions, entry_session, max_hold) > pilot_end
