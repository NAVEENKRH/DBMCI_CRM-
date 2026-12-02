"""Business rules for changing a lead. Every route goes through here."""
from flask import current_app

from .extensions import db
from .gcal import sync_calendar
from .mailer import send_email
from .models import (CLOSED, DNP, FINISHED_STAGES, STAGES, STAGES_NEEDING_REASON, STAGES_NEEDING_TIME,
                     User, get_setting, log_activity)
from .timeutil import fmt_when, now_utc


class Denied(Exception):
    pass


class Invalid(Exception):
    pass


def can_edit(user, lead):
    return bool(user and (user.full_access or (lead.owner_id is not None and lead.owner_id == user.id)))


def require_edit(user, lead):
    if not can_edit(user, lead):
        raise Denied(f"View only — assigned to {lead.owner.name if lead.owner else 'nobody'}")


def apply_update(lead, user, stage, remark="", next_at=None, reminder=False, tags=None):
    """Validate and apply a stage/remark/next-action update. Commits. Returns list of change labels."""
    require_edit(user, lead)
    remark = (remark or "").strip()
    if stage not in STAGES:
        raise Invalid("Pick a stage.")
    if stage in STAGES_NEEDING_TIME and not next_at:
        raise Invalid(f"{stage} needs a date and time for the next call.")
    if stage in STAGES_NEEDING_REASON and not remark:
        raise Invalid(f"Add a short reason for {stage}.")
    if stage in FINISHED_STAGES:
        next_at, reminder = None, False
    if not next_at:
        reminder = False

    changes = []
    old_stage = lead.stage
    if stage != old_stage:
        log_activity(lead, "stage", f"Moved {old_stage} → {stage}", user, {"from": old_stage, "to": stage})
        lead.stage = stage
        changes.append("stage")
    if stage == DNP:
        lead.attempts = (lead.attempts or 0) + 1
        if stage == old_stage:
            log_activity(lead, "stage", f"Marked DNP again (attempt {lead.attempts})", user)
    if remark:
        log_activity(lead, "remark", remark, user)
        lead.last_remark = remark
        changes.append("remark")
    if tags is not None:
        lead.tags = sorted(set(tags))
    if next_at != lead.next_action_at:
        if next_at:
            log_activity(lead, "next", f"Next action set for {fmt_when(next_at)}", user)
        elif lead.next_action_at:
            log_activity(lead, "next", "Next action cleared", user)
        lead.next_action_at = next_at
        changes.append("next")
    if bool(reminder) != bool(lead.reminder_on):
        log_activity(lead, "reminder", "Google Calendar reminder on" if reminder else "Google Calendar reminder off", user)
        changes.append("reminder")
    lead.reminder_on = bool(reminder)
    if user.id == lead.owner_id:
        lead.repeat_unseen = False
    db.session.commit()
    sync_calendar(lead)

    if stage == CLOSED and old_stage != CLOSED:
        maybe_send_closing_email(lead)
    return changes


def maybe_send_closing_email(lead):
    if not get_setting("closing_email_enabled") or lead.closing_email_sent_at or not lead.email or lead.is_demo:
        return False
    subject = (get_setting("closing_email_subject") or "").replace("{name}", lead.name)
    body = (get_setting("closing_email_body") or "").replace("{name}", lead.name)
    ok = send_email(lead.email, subject, body, kind="closing", lead_id=lead.id, commit=False)
    if ok:
        lead.closing_email_sent_at = now_utc()
        log_activity(lead, "email", f"Closing email sent to {lead.email}")
    else:
        log_activity(lead, "email", "Closing email could not be sent (see Settings → Email log)")
    db.session.commit()
    return ok


def reassign(lead, user, new_owner: User, note=None):
    if not user.full_access:
        raise Denied("Only the manager or operations can reassign leads.")
    if lead.owner_id == (new_owner.id if new_owner else None):
        return False
    old = lead.owner.name if lead.owner else "nobody"
    lead.owner_id = new_owner.id if new_owner else None
    lead.owner = new_owner
    lead.assigned_at = now_utc()
    log_activity(lead, "assign", f"Reassigned {old} → {new_owner.name if new_owner else 'nobody'}" + (f" ({note})" if note else ""), user)
    _ = current_app
    return True
