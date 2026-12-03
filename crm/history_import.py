"""Import call work (owner, stage, follow-up, remarks) done in the old call sheet, for leads already in the CRM.

CSV columns: phone, owner, stage, reason, fu (YYYY-MM-DDTHH:MM, IST), remarks (" || " between calls), enquiry_date.
Leads are matched by phone number, so run the sheet sync first.

Safe to run again with a newer export of the old sheet:
- leads seen for the first time get the full history;
- leads imported before get only the remarks that are new, plus the latest stage, owner and follow-up;
- leads someone has already worked on inside the CRM are left alone, so CRM work is never overwritten.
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
CRM_WORK = ("stage", "remark", "next")  # activity kinds an agent creates when updating a lead in the CRM


def _norm(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _parse_fu(fu, stage):
    fu = (fu or "").strip()
    if not fu or stage in FINISHED_STAGES:
        return None
    try:
        return datetime.fromisoformat(fu).replace(tzinfo=IST)
    except ValueError:
        return None


def import_history(text, by_user):
    reader = csv.DictReader(io.StringIO(text))
    missing = {"phone", "owner", "stage", "remarks"} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"The file is missing column(s): {', '.join(sorted(missing))}")
    users = {u.name.lower(): u for u in db.session.execute(select(User)).scalars()}
    stats = {"rows": 0, "updated": 0, "refreshed": 0, "unchanged": 0, "worked_in_crm": 0,
             "not_found": 0, "unknown_owner": 0}
    last_import = {}
    for lead_id, at in db.session.execute(select(Activity.lead_id, Activity.created_at).where(Activity.kind == "import")):
        last_import[lead_id] = max(at, last_import.get(lead_id, at))
    now = now_utc()
    for row in reader:
        stats["rows"] += 1
        phone = normalize_phone(row.get("phone"))
        lead = db.session.execute(select(Lead).where(Lead.phone == phone)).unique().scalar_one_or_none() if phone else None
        if not lead:
            stats["not_found"] += 1
            continue
        owner = users.get((row.get("owner") or "").strip().lower())
        if owner is None:
            stats["unknown_owner"] += 1
        stage = (row.get("stage") or "").strip()
        stage = stage if stage in STAGES else UNTOUCHED
        remarks = [r.strip() for r in (row.get("remarks") or "").split("||") if r.strip()]
        reason = (row.get("reason") or "").strip()
        fu_at = _parse_fu(row.get("fu"), stage)

        if lead.id in last_import:
            # ---- refresh a lead imported before ----
            crm_work = db.session.execute(select(Activity.id).where(
                Activity.lead_id == lead.id, Activity.kind.in_(CRM_WORK), Activity.user_id.isnot(None),
                Activity.created_at > last_import[lead.id]).limit(1)).first()
            if crm_work:
                stats["worked_in_crm"] += 1
                continue
            have = db.session.execute(select(Activity.message).where(
                Activity.lead_id == lead.id, Activity.kind == "remark").order_by(Activity.created_at)).scalars().all()
            pool = [_norm(m) for m in have]
            new = []
            for r in remarks:  # multiset difference, keeps sheet order
                k = _norm(r)
                if k in pool:
                    pool.remove(k)
                else:
                    new.append(r)
            changes = []
            if lead.stage != stage:
                changes.append(f"stage {lead.stage} → {stage}")
            if owner and lead.owner_id != owner.id:
                changes.append(f"owner {lead.owner.name if lead.owner else 'nobody'} → {owner.name}")
            if fu_at != lead.next_action_at and not (fu_at is None and stage in FINISHED_STAGES):
                changes.append("follow-up " + (fu_at.strftime("%d %b %I:%M %p") if fu_at else "cleared"))
            if not new and not changes:
                stats["unchanged"] += 1
                continue
            for i, text_ in enumerate(new):  # new calls: stamped just now, in order
                db.session.add(Activity(lead_id=lead.id, user_id=owner.id if owner else lead.owner_id, kind="remark",
                                        message=text_, created_at=now - timedelta(seconds=len(new) - i),
                                        data={"imported": True}))
            if owner:
                lead.owner_id, lead.owner = owner.id, owner
            lead.stage = stage
            lead.attempts = max(lead.attempts or 0, sum(1 for r in remarks if ATTEMPT_WORDS.search(r)))
            if stage == DNP and lead.attempts == 0:
                lead.attempts = 1
            if new:
                lead.last_remark = new[-1]
            elif reason and stage in FINISHED_STAGES:
                lead.last_remark = lead.last_remark or reason
            lead.next_action_at = fu_at
            parts = changes + ([f"{len(new)} new remark{'s' if len(new) != 1 else ''}"] if new else [])
            db.session.add(Activity(lead_id=lead.id, user_id=by_user.id if by_user else None, kind="import",
                                    message="Updated from the old call sheet: " + ", ".join(parts), created_at=now))
            stats["refreshed"] += 1
            continue

        # ---- first import of this lead ----
        try:
            enq = datetime.strptime(row.get("enquiry_date") or "", "%Y-%m-%d").date()
        except ValueError:
            enq = (lead.first_enquiry_at or now).astimezone(IST).date()
        # timeline: one remark per call, a day apart from the enquiry date, never in the future
        for i, text_ in enumerate(remarks):
            when = datetime.combine(enq + timedelta(days=i + 1), time(11, 0), tzinfo=IST)
            db.session.add(Activity(lead_id=lead.id, user_id=owner.id if owner else None, kind="remark", message=text_,
                                    created_at=min(when, now - timedelta(seconds=len(remarks) - i)),
                                    data={"imported": True}))
        if owner:
            lead.owner_id, lead.owner = owner.id, owner
        lead.assigned_at = lead.first_enquiry_at or lead.assigned_at
        lead.stage = stage
        lead.attempts = sum(1 for r in remarks if ATTEMPT_WORDS.search(r))
        if stage == DNP and lead.attempts == 0:
            lead.attempts = 1
        lead.last_remark = remarks[-1] if remarks else (reason or None)
        lead.next_action_at = fu_at
        lead.reminder_on = False
        note = f"Imported past call work: stage {stage}" + (f" ({reason})" if reason else "") + \
               (f", owner {owner.name}" if owner else "") + f", {len(remarks)} remark{'s' if len(remarks) != 1 else ''}"
        db.session.add(Activity(lead_id=lead.id, user_id=by_user.id if by_user else None, kind="import", message=note,
                                created_at=now))
        stats["updated"] += 1
    db.session.commit()
    return stats
