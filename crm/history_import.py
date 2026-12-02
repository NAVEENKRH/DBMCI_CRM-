"""One-time import of past call work (owner, stage, follow-up, remarks) for leads already in the CRM.

CSV columns: phone, owner, stage, reason, fu (YYYY-MM-DDTHH:MM, IST), remarks (" || " between calls), enquiry_date.
Leads are matched by phone number, so run the sheet sync first. Safe to run twice: leads already imported are skipped.
"""
import csv
import io
import re
from datetime import datetime, time, timedelta

from sqlalchemy import select

from .extensions import db
from .models import DNP, FINISHED_STAGES, STAGES, UNTOUCHED, Activity, Lead, User
from .phone import normalize_phone
from .timeutil import IST, now_utc

ATTEMPT_WORDS = re.compile(r"dnp|busy|switch|swtch|no incoming|not reachable|out of network|hung|\bso\b|disconn|not picking", re.I)


def import_history(text, by_user):
    reader = csv.DictReader(io.StringIO(text))
    missing = {"phone", "owner", "stage", "remarks"} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"The file is missing column(s): {', '.join(sorted(missing))}")
    users = {u.name.lower(): u for u in db.session.execute(select(User)).scalars()}
    stats = {"rows": 0, "updated": 0, "not_found": 0, "already_imported": 0, "unknown_owner": 0}
    already = set(db.session.execute(select(Activity.lead_id).where(Activity.kind == "import")).scalars())
    now = now_utc()
    for row in reader:
        stats["rows"] += 1
        phone = normalize_phone(row.get("phone"))
        lead = db.session.execute(select(Lead).where(Lead.phone == phone)).unique().scalar_one_or_none() if phone else None
        if not lead:
            stats["not_found"] += 1
            continue
        if lead.id in already:
            stats["already_imported"] += 1
            continue
        owner = users.get((row.get("owner") or "").strip().lower())
        if owner is None:
            stats["unknown_owner"] += 1
        stage = (row.get("stage") or "").strip()
        stage = stage if stage in STAGES else UNTOUCHED
        try:
            enq = datetime.strptime(row.get("enquiry_date") or "", "%Y-%m-%d").date()
        except ValueError:
            enq = (lead.first_enquiry_at or now).astimezone(IST).date()
        remarks = [r.strip() for r in (row.get("remarks") or "").split("||") if r.strip()]
        reason = (row.get("reason") or "").strip()

        # timeline: one remark per call, a day apart from the enquiry date, never in the future
        for i, text_ in enumerate(remarks):
            when = datetime.combine(enq + timedelta(days=i + 1), time(11, 0), tzinfo=IST)
            db.session.add(Activity(lead_id=lead.id, user_id=owner.id if owner else None, kind="remark", message=text_,
                                    created_at=min(when, now), data={"imported": True}))
        if owner:
            lead.owner_id, lead.owner = owner.id, owner
        lead.assigned_at = lead.first_enquiry_at or lead.assigned_at
        lead.stage = stage
        lead.attempts = sum(1 for r in remarks if ATTEMPT_WORDS.search(r))
        if stage == DNP and lead.attempts == 0:
            lead.attempts = 1
        lead.last_remark = remarks[-1] if remarks else (reason or None)
        fu = (row.get("fu") or "").strip()
        lead.next_action_at = None
        if fu and stage not in FINISHED_STAGES:
            try:
                lead.next_action_at = datetime.fromisoformat(fu).replace(tzinfo=IST)
            except ValueError:
                pass
        lead.reminder_on = False
        note = f"Imported past call work: stage {stage}" + (f" ({reason})" if reason else "") + \
               (f", owner {owner.name}" if owner else "") + f", {len(remarks)} remark{'s' if len(remarks) != 1 else ''}"
        db.session.add(Activity(lead_id=lead.id, user_id=by_user.id if by_user else None, kind="import", message=note,
                                created_at=now))
        stats["updated"] += 1
    db.session.commit()
    return stats
