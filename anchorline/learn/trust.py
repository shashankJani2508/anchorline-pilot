"""R9 learning loop: update source trust from realised outcomes.

For each closed trade:
    score  = +1 if the trade's return beat SPY over the same holding period, else -1
    weight = clamp(weight * (1 + alpha * score), trust_min, trust_max)
applied to every source the trade cited. Every change is logged with its reason.
Signal confidence is later weighted by trust: confidence x min(1.2, mean trust of cited sources).
"""
from __future__ import annotations

from .. import db
from ..config.rules import current_rules

FORMULA = ("score = +1 if trade return > SPY return over the same hold, else -1; "
           "new_trust = clamp(old_trust x (1 + alpha x score), trust_min, trust_max); "
           "trust-weighted confidence = model confidence x min(1.2, mean trust of cited sources)")


def update_weight(old: float, score: int, alpha: float, lo: float, hi: float) -> float:
    return round(max(lo, min(hi, old * (1 + alpha * score))), 4)


def run() -> list[dict]:
    _, rules = current_rules()
    changes = []
    for t in db.query("SELECT * FROM trades WHERE status='closed' AND learned=0 ORDER BY exit_at"):
        score = int(t["score"] or (1 if (t["excess_ret"] or 0) > 0 else -1))
        for src in db.loads(t["sources"], []):
            row = db.one("SELECT trust_weight FROM sources WHERE name=?", (src,))
            if not row:
                continue
            old = float(row["trust_weight"])
            new = update_weight(old, score, rules["trust_alpha"], rules["trust_min"], rules["trust_max"])
            reason = (f"trade #{t['id']} {t['symbol']}: return {float(t['pnl_pct'] or 0):+.2%} vs SPY "
                      f"{float(t['spy_ret'] or 0):+.2%} -> score {score:+d}")
            db.execute("UPDATE sources SET trust_weight=?, updated_at=? WHERE name=?", (new, db.iso(), src))
            db.execute("INSERT INTO source_weight_history(source,ts,old_weight,new_weight,trade_id,score,reason) VALUES(?,?,?,?,?,?,?)",
                       (src, db.iso(), old, new, t["id"], score, reason))
            changes.append({"source": src, "old": old, "new": new, "reason": reason})
        db.execute("UPDATE trades SET learned=1 WHERE id=?", (t["id"],))
    return changes
