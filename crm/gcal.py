"""Google Calendar reminders, without Google Cloud setup.

When an agent ticks "Add to my Google Calendar", the CRM emails them a standard
calendar invite (iCalendar, METHOD:REQUEST) from the Workspace mailbox. Google
Calendar adds it to their calendar with their normal pop-up notifications.
Changing the time sends an update (same UID, higher SEQUENCE); closing,
unticking or reassigning sends a cancellation, and the new owner gets a new invite.
"""
import secrets
from datetime import timedelta, timezone
from urllib.parse import quote

from flask import current_app

from .extensions import db
from .mailer import send_email
from .models import FINISHED_STAGES, User, log_activity
from .timeutil import fmt_when, now_utc

EVENT_MINUTES = 15


def _ics_escape(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line):
    out, b = [], line.encode()
    while len(b) > 74:
        cut = 74
        while (b[cut] & 0xC0) == 0x80:  # don't split a UTF-8 character
            cut -= 1
        out.append(b[:cut].decode())
        b = b" " + b[cut:]
    out.append(b.decode())
    return "\r\n".join(out)


def _utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_ics(lead, owner, method, start, seq):
    organizer = current_app.config["SMTP_USER"] or "crm@example.com"
    base = current_app.config["APP_BASE_URL"].rstrip("/")
    end = start + timedelta(minutes=EVENT_MINUTES)
    desc = (f"{lead.stage} — {lead.name}\nPhone: {lead.phone}\nLast remark: {lead.last_remark or '—'}\n"
            f"Open in CRM: {base}/leads?lead={lead.id}")
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//DBMCI CRM//EN", "VERSION:2.0", "CALSCALE:GREGORIAN", f"METHOD:{method}",
        "BEGIN:VEVENT", f"UID:{lead.cal_uid}", f"SEQUENCE:{seq}", f"DTSTAMP:{_utc(now_utc())}",
        f"DTSTART:{_utc(start)}", f"DTEND:{_utc(end)}",
        f"SUMMARY:{_ics_escape(f'Call {lead.name} ({lead.stage})')}",
        f"DESCRIPTION:{_ics_escape(desc)}",
        f"ORGANIZER;CN={_ics_escape(current_app.config['MAIL_FROM_NAME'])}:mailto:{organizer}",
        f"ATTENDEE;CN={_ics_escape(owner.name)};ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:{owner.email}",
        f"STATUS:{'CANCELLED' if method == 'CANCEL' else 'CONFIRMED'}", "TRANSP:OPAQUE",
        "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT10M", "DESCRIPTION:Call reminder", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def google_link(lead):
    """Fallback 'Add to Google Calendar' link (manual)."""
    if not lead.next_action_at:
        return ""
    start = lead.next_action_at
    end = start + timedelta(minutes=EVENT_MINUTES)
    base = current_app.config["APP_BASE_URL"].rstrip("/")
    details = f"{lead.stage} — last remark: {lead.last_remark or '—'}\nOpen in CRM: {base}/leads?lead={lead.id}"
    return ("https://calendar.google.com/calendar/render?action=TEMPLATE"
            f"&text={quote(f'Call {lead.name} ({lead.stage})')}&dates={_utc(start)}/{_utc(end)}"
            f"&details={quote(details)}")


def _send(lead, owner, method):
    lead.cal_seq = (lead.cal_seq or 0) + 1
    ics = build_ics(lead, owner, method, lead.cal_at if method == "CANCEL" else lead.next_action_at, lead.cal_seq)
    if method == "CANCEL":
        subject = f"Cancelled: call {lead.name}"
        body = f"The calendar reminder to call {lead.name} has been removed (lead updated in the CRM)."
    else:
        subject = f"Call {lead.name} ({lead.stage}) — {fmt_when(lead.next_action_at)}"
        body = (f"Hi {owner.name},\n\nThis adds a reminder to your Google Calendar to call {lead.name} "
                f"at {fmt_when(lead.next_action_at)}.\n\nLast remark: {lead.last_remark or '—'}\n\n— DBMCI CRM")
    return send_email(owner.email, subject, body, kind="calendar", lead_id=lead.id, commit=False,
                      calendar=(ics, method))


def _script_send(lead, owner, method, update):
    """Create / move / delete a real Google Calendar event through the Apps Script."""
    from . import gscript
    base = current_app.config["APP_BASE_URL"].rstrip("/")
    try:
        if method == "CANCEL":
            if lead.cal_uid and "@dbmci-crm" not in lead.cal_uid:
                gscript.call("delete_event", id=lead.cal_uid)
            return True
        start = lead.next_action_at
        fields = dict(title=f"Call {lead.name} ({lead.stage})", start=start.isoformat(),
                      end=(start + timedelta(minutes=EVENT_MINUTES)).isoformat(),
                      description=(f"{lead.stage} — {lead.name}\nPhone: {lead.phone}\n"
                                   f"Last remark: {lead.last_remark or '—'}\nOpen in CRM: {base}/leads?lead={lead.id}"))
        if update and lead.cal_uid and "@dbmci-crm" not in lead.cal_uid:
            try:
                gscript.call("update_event", id=lead.cal_uid, **fields)
                return True
            except gscript.ScriptError:
                pass  # event was deleted in Calendar: create a fresh one
        data = gscript.call("create_event", guest=owner.email, **fields)
        lead.cal_uid = data["id"]
        return True
    except gscript.ScriptError as e:
        current_app.logger.warning("calendar script failed for lead %s: %s", lead.id, e)
        from .models import EmailLog
        db.session.add(EmailLog(lead_id=lead.id, to=owner.email, subject=f"Calendar: call {lead.name}",
                                kind="calendar", status="failed", error=str(e)[:500]))
        return False


def _deliver(lead, owner, method, update=False):
    from . import gscript
    if gscript.configured():
        return _script_send(lead, owner, method, update)
    return _send(lead, owner, method)


def sync_calendar(lead):
    """Bring the owner's Google Calendar in line with the lead. Commits. Never raises."""
    try:
        want = bool(lead.reminder_on and lead.next_action_at and lead.owner_id and lead.stage not in FINISHED_STAGES)
        changed = False
        if lead.cal_owner_id and (not want or lead.cal_owner_id != lead.owner_id):
            old = db.session.get(User, lead.cal_owner_id)
            if old:
                ok = _deliver(lead, old, "CANCEL")
                log_activity(lead, "reminder", f"Google Calendar reminder removed for {old.name}" + ("" if ok else " (email failed)"))
            lead.cal_owner_id, lead.cal_at = None, None
            changed = True
        if want and (lead.cal_owner_id != lead.owner_id or lead.cal_at != lead.next_action_at):
            from . import gscript
            if not lead.cal_uid and not gscript.configured():
                lead.cal_uid = f"lead-{lead.id}-{secrets.token_hex(6)}@dbmci-crm"
            owner = db.session.get(User, lead.owner_id)
            update = lead.cal_owner_id == owner.id
            ok = _deliver(lead, owner, "REQUEST", update)
            if ok:  # only remember it once it really reached the calendar, so the next save retries
                lead.cal_owner_id, lead.cal_at = owner.id, lead.next_action_at
            log_activity(lead, "reminder", f"Google Calendar reminder {'moved to' if update else 'sent to ' + owner.name + ' for'} "
                                           f"{fmt_when(lead.next_action_at)}" + ("" if ok else " — FAILED, see Settings → Recent emails; save again to retry"))
            changed = True
        if changed:
            db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.exception("calendar sync failed for lead %s", lead.id)
