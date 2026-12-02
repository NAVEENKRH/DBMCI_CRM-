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
    from . import gscript
    c = current_app.config
    return gscript.configured() or bool(c["SMTP_USER"] and c["SMTP_APP_PASSWORD"])


def _send_once(to, subject, body, calendar=None):
    from . import gscript
    c = current_app.config
    if gscript.configured() and not calendar:
        gscript.call("send_mail", to=to, subject=subject, body=body, from_name=c["MAIL_FROM_NAME"])
        return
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
    user = c["SMTP_USER"].strip()
    password = c["SMTP_APP_PASSWORD"].replace(" ", "").strip()  # Google shows app passwords in groups of 4
    errors = []
    # Try STARTTLS on 587 first, then SSL on 465 (some hosts close one of the two).
    for mode, port in (("starttls", 587), ("ssl", 465)):
        step = "connect"
        try:
            ctx = ssl.create_default_context()
            if mode == "ssl":
                server = smtplib.SMTP_SSL(c["SMTP_HOST"], port, timeout=20, context=ctx)
            else:
                server = smtplib.SMTP(c["SMTP_HOST"], port, timeout=20)
            with server as s:
                if mode == "starttls":
                    step = "starttls"
                    s.ehlo()
                    s.starttls(context=ctx)
                    s.ehlo()
                step = "login"
                s.login(user, password)
                step = "send"
                s.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError as e:
            raise RuntimeError(f"Gmail rejected the login for {user} (check SMTP_USER and the app password): "
                               f"{e.smtp_code} {e.smtp_error.decode(errors='ignore')[:120]}") from e
        except Exception as e:  # noqa: BLE001
            errors.append(f"port {port} at {step}: {type(e).__name__}: {e}")
    raise RuntimeError(" | ".join(errors))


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
