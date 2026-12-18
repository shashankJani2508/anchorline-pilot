"""Outgoing mail. Hard guardrail: only the report address and the team's own alert address."""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .. import db
from ..settings import get_settings
from ..util import log, retry


class RecipientNotAllowed(RuntimeError):
    pass


def send(to: str, subject: str, text: str, html: str | None = None, *, in_reply_to: str | None = None,
         kind: str = "report") -> str:
    s = get_settings()
    to = (to or "").strip()
    if to.lower() not in s.allowed_recipients():
        raise RecipientNotAllowed(f"refusing to email {to!r}: not the report or team alert address")
    if kind == "alert" and to.lower() == s.report_to.lower() and s.report_to.lower() != s.alert_to.lower():
        raise RecipientNotAllowed("failure alerts never go to the report address")
    msg = EmailMessage()
    msg["From"] = f"Anchorline Pilot <{s.mail_address}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    mid = make_msgid(domain=(s.mail_address.split("@")[-1] or "anchorline.local"))
    msg["Message-ID"] = mid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    def go():
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=30) as smtp:
            smtp.login(s.mail_address, s.mail_password)
            smtp.send_message(msg)

    status = "sent"
    try:
        if not s.mail_address or not s.mail_password:
            raise RuntimeError("mailbox credentials not configured")
        if s.mail_transport == "relay":
            # This host blocks outbound SMTP: hand the finished message to the relay queue (sent within minutes).
            db.execute("INSERT OR IGNORE INTO outbox(message_id,to_addr,raw,created_at,status) VALUES(?,?,?,?,?)",
                       (mid, to, msg.as_string(), db.iso(), "queued"))
            status = "queued for relay"
        else:
            retry(go, attempts=3, base=2.0, what="smtp send")
    except Exception as e:
        status = f"failed: {e}"[:200]
        log.error("email to %s failed: %s", to, e)
        raise
    finally:
        db.execute(
            "INSERT OR IGNORE INTO emails(message_id,direction,from_addr,to_addr,subject,received_at,body,category,action,"
            "reply_status,processed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (mid, "out", s.mail_address, to, subject, db.iso(), text[:20000], kind, "sent", status, db.iso()),
        )
    return mid


_last_alert: dict[str, float] = {}


def alert(subject: str, body: str) -> None:
    """Failure alert to the team's own address only (rate-limited per subject)."""
    import time
    s = get_settings()
    key = subject[:80]
    if time.time() - _last_alert.get(key, 0) < 3600:
        return
    _last_alert[key] = time.time()
    try:
        send(s.alert_to, f"[Anchorline ALERT] {subject}", body, kind="alert")
    except Exception as e:
        log.error("could not send alert: %s", e)
