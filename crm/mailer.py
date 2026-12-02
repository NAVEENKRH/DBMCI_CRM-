"""Email through Gmail / Google Workspace SMTP with an app password."""
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from flask import current_app

from .extensions import db
from .models import EmailLog

log = logging.getLogger(__name__)


def smtp_configured():
    c = current_app.config
    return bool(c["SMTP_USER"] and c["SMTP_APP_PASSWORD"])


def _send_once(to, subject, body, calendar=None):
    c = current_app.config
    msg = EmailMessage()
    msg["From"] = formataddr((c["MAIL_FROM_NAME"], c["SMTP_USER"]))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if calendar:
        ics, method = calendar
        # text/calendar alternative is what makes Gmail / Google Calendar treat it as an invite
        msg.add_alternative(ics, subtype="calendar", params={"method": method})
        msg.add_attachment(ics.encode(), maintype="application", subtype="ics", filename="invite.ics")
    with smtplib.SMTP(c["SMTP_HOST"], c["SMTP_PORT"], timeout=20) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(c["SMTP_USER"], c["SMTP_APP_PASSWORD"])
        s.send_message(msg)


def send_email(to, subject, body, kind, lead_id=None, commit=True, calendar=None):
    """Send, retry once, and log the result. Never raises."""
    if not to:
        status, error = "skipped", "no address"
    elif not smtp_configured():
        status, error = "skipped", "SMTP not configured"
    else:
        status, error = "sent", None
        for attempt in (1, 2):
            try:
                _send_once(to, subject, body, calendar)
                status, error = "sent", None
                break
            except Exception as e:  # noqa: BLE001 — log and carry on, email must never crash the app
                status, error = "failed", f"{type(e).__name__}: {e}"
                log.warning("email %s to %s failed (attempt %s): %s", kind, to, attempt, error)
    db.session.add(EmailLog(lead_id=lead_id, to=to or "", subject=subject, kind=kind, status=status, error=error))
    if commit:
        db.session.commit()
    return status == "sent"
