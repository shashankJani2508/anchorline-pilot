"""Outbound-mail relay queue.

Some hosts (Railway's free and trial plans) block outbound SMTP. With MAIL_TRANSPORT=relay the sender puts each
finished message in the `outbox` table; a scheduled GitHub Actions job (.github/workflows/mail-relay.yml) fetches
queued messages over HTTPS with a shared token, sends them through the system mailbox, and acknowledges each one.
The recipient allowlist is enforced both here and in the relay script.
"""
from __future__ import annotations

import hmac

from .. import db
from ..settings import get_settings
from ..util import log


def token_ok(given: str | None) -> bool:
    want = get_settings().relay_token
    return bool(want) and bool(given) and hmac.compare_digest(want, given)


def pending(limit: int = 20) -> list[dict]:
    """Queued messages, each claimed for 10 minutes so that two relays never send the same message twice.
    A claim that is not acknowledged in time (relay crashed) returns the message to the queue."""
    from datetime import datetime, timedelta, timezone
    allowed = get_settings().allowed_recipients()
    stale = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
    rows = db.query("SELECT id, message_id, to_addr, raw, status FROM outbox WHERE attempts<10 AND (status='queued' OR "
                    "(status LIKE 'claimed:%' AND substr(status, 9) < ?)) ORDER BY id LIMIT ?", (stale, limit))
    out = []
    for r in rows:
        if (r["to_addr"] or "").lower() not in allowed:
            continue
        cur = db.execute("UPDATE outbox SET status=? WHERE id=? AND status=?", ("claimed:" + db.iso(), r["id"], r["status"]))
        if getattr(cur, "rowcount", 1):
            out.append({k: r[k] for k in ("id", "message_id", "to_addr", "raw")})
    return out


def ack(outbox_id: int, ok: bool, error: str = "") -> dict:
    row = db.one("SELECT * FROM outbox WHERE id=?", (outbox_id,))
    if not row:
        return {"ok": False, "error": "unknown id"}
    if ok:
        db.execute("UPDATE outbox SET status='sent', sent_at=?, attempts=attempts+1 WHERE id=?", (db.iso(), outbox_id))
        db.execute("UPDATE emails SET reply_status=? WHERE message_id=?", (f"sent via relay {db.iso()}", row["message_id"]))
    else:
        db.execute("UPDATE outbox SET status='queued', attempts=attempts+1, error=? WHERE id=?", (error[:300], outbox_id))
        db.execute("UPDATE emails SET reply_status=? WHERE message_id=?", (f"relay retrying: {error[:150]}", row["message_id"]))
    return {"ok": True}


def resend_failed_replies() -> list[str]:
    """One-time repair: replies to the pilot address that failed while outbound SMTP was blocked are sent again,
    threaded to the original email and marked as delayed. Runs once (kv flag)."""
    if db.kv_get("resend_failed_replies_done"):
        return []
    s = get_settings()
    from .sender import send
    done = []
    rows = db.query("SELECT * FROM emails WHERE direction='out' AND category!='report' AND category!='alert' "
                    "AND lower(to_addr)=? AND reply_status LIKE 'failed%' ORDER BY id", (s.report_to.lower(),))
    seen = set()
    for r in rows:
        if r["subject"] in seen:
            continue
        seen.add(r["subject"])
        orig_subject = (r["subject"] or "").removeprefix("Re: ").rsplit(" - ", 1)[0]
        orig = db.one("SELECT message_id, received_at FROM emails WHERE direction='in' AND subject=? ORDER BY id DESC LIMIT 1",
                      (orig_subject,))
        note = ("[Delayed delivery: this reply was written when your email arrived, but our hosting provider blocked "
                "outgoing mail, so it is only reaching you now. The change itself was applied immediately, as stated "
                "below.]\n\n")
        try:
            send(s.report_to, r["subject"], note + (r["body"] or ""), in_reply_to=orig["message_id"] if orig else None,
                 kind=r["category"] or "reply")
            done.append(r["subject"])
        except Exception as e:
            log.error("resend of %r failed: %s", r["subject"], e)
    db.kv_set("resend_failed_replies_done", db.iso())
    return done
