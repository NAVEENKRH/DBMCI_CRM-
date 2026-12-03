"""Daily intake: sheet rows -> de-duplicated, assigned leads.

Rules (by the existing lead's current stage when its number comes in again):
  Untouched                        -> no new lead; add source/date, enquiry count +1
  Interested / Callback            -> no new lead, no reassignment; count +1; email the owner
  DNP / Not Interested / Buy Later
  / Closed / Lost                  -> reopen the same lead: Untouched, next agent in round robin
  Other (wrong number etc.)        -> skip
A sheet row is processed once, ever (fingerprint), so re-running a sync is harmless.
"""
import hashlib
import logging
from collections import OrderedDict
from dataclasses import dataclass, field

from flask import current_app
from sqlalchemy import select, text

from .assign import RoundRobin
from .extensions import db
from .gcal import sync_calendar
from .mailer import send_email
from .models import (ALERT_STAGES, OTHER, REOPEN_STAGES, SOURCE_LANDING, SOURCE_MARKETING, SOURCE_SHORT, UNTOUCHED, Enquiry, ImportIssue,
                     Lead, SheetRow, SyncRun, get_setting, log_activity)
from .phone import normalize_phone
from .sheets import SheetError, fetch_tab_csv, parse_csv, parse_sheet_date
from .timeutil import fmt_date, now_utc

log = logging.getLogger(__name__)
LOCK_KEY = 4242001


class SyncBusy(Exception):
    pass


def fingerprint(tab_ref, rec):
    key = "|".join([str(tab_ref), normalize_phone(rec.raw_phone) or rec.raw_phone.strip(), rec.raw_date.strip(),
                    rec.email.strip().lower(), rec.name.strip().lower()])
    return hashlib.sha256(key.encode()).hexdigest()


def _chunks(seq, n=1000):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


@dataclass
class Group:
    phone: str
    rows: list = field(default_factory=list)  # (source, enquiry_at, record, fingerprint)

    @property
    def first_at(self):
        ds = [r[1] for r in self.rows if r[1]]
        return min(ds) if ds else None

    @property
    def last_at(self):
        ds = [r[1] for r in self.rows if r[1]]
        return max(ds) if ds else None

    def first(self, attr):
        for r in self.rows:
            v = getattr(r[2], attr)
            if v:
                return v
        return ""

    @property
    def sources(self):
        return list(OrderedDict.fromkeys(r[0] for r in self.rows))


def short(source):
    return SOURCE_SHORT.get(source, source)


def run_sync(trigger, user=None, fetch=fetch_tab_csv):
    """Run one sync. Returns the SyncRun. Raises SyncBusy if another sync holds the lock."""
    db.session.rollback()
    got = db.session.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LOCK_KEY}).scalar()
    if not got:
        db.session.rollback()
        raise SyncBusy()
    run = SyncRun(trigger=trigger, user_id=user.id if user else None, status="running")
    db.session.add(run)
    db.session.flush()
    alerts, cal_cleanup = [], []
    try:
        stats = _do_sync(run, fetch, alerts, cal_cleanup)
        run.stats, run.status, run.finished_at = stats, "ok", now_utc()
        db.session.commit()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        log.exception("sync failed")
        run = SyncRun(trigger=trigger, user_id=user.id if user else None, status="error",
                      error=str(e), finished_at=now_utc(), stats={})
        db.session.add(run)
        db.session.commit()
        return run
    for to, subject, body, lead_id in alerts:
        send_email(to, subject, body, kind="repeat", lead_id=lead_id)
    for lead_id in cal_cleanup:
        lead = db.session.get(Lead, lead_id)
        if lead:
            sync_calendar(lead)
    return run


def _do_sync(run, fetch, alerts, cal_cleanup):
    sheet_id = current_app.config["SHEET_ID"]
    order = get_setting("date_order") or "DMY"
    tabs = {s: str(t).strip() for s, t in (get_setting("source_tabs") or {}).items() if str(t).strip()}
    if not tabs:
        raise SheetError("No sheet tabs configured. Add them in Settings → Lead sources.")
    now = now_utc()
    stats = {"rows_read": {}, "new_rows": 0, "new_leads": 0, "merged": 0, "reopened": 0,
             "repeat_alerts": 0, "skipped": 0, "issues": 0, "unassigned": 0}

    # 1. read every tab
    records = []  # (source, tab_ref, rec)
    from .demo import due_demo_rows
    from .timeutil import IST
    demo = due_demo_rows(now.astimezone(IST).date())
    demo_phones = {normalize_phone(r.raw_phone) for rs in demo.values() for r in rs}
    known = [SOURCE_MARKETING, SOURCE_LANDING]
    ordered_tabs = sorted(tabs.items(), key=lambda kv: (known.index(kv[0]) if kv[0] in known else 99, kv[0]))
    for source, tab_ref in ordered_tabs:
        recs = parse_csv(fetch(sheet_id, tab_ref), tab_ref) + demo.get(source, [])
        stats["rows_read"][source] = len(recs)
        records += [(source, tab_ref, r) for r in recs]

    # 2. drop rows already processed
    fps = {}
    for source, tab_ref, rec in records:
        fps.setdefault(fingerprint(tab_ref, rec), (source, tab_ref, rec))
    seen = set()
    for chunk in _chunks(fps.keys()):
        seen.update(db.session.execute(select(SheetRow.fingerprint).where(SheetRow.fingerprint.in_(chunk))).scalars())
    fresh = [(fp, *v) for fp, v in fps.items() if fp not in seen]
    stats["new_rows"] = len(fresh)

    # 3. validate + group by normalised phone
    groups = OrderedDict()
    sheet_rows = []
    for fp, source, tab_ref, rec in fresh:
        phone = normalize_phone(rec.raw_phone)
        if not phone:
            db.session.add(ImportIssue(sync_run_id=run.id, tab=f"{short(source)} ({tab_ref})", row_number=rec.row_number,
                                       raw_name=rec.name[:200], raw_phone=rec.raw_phone[:80],
                                       reason="Missing phone number" if not rec.raw_phone else "Not a valid Indian mobile number"))
            stats["issues"] += 1
            sheet_rows.append((fp, tab_ref, None))
            continue
        when = parse_sheet_date(rec.raw_date, order)
        if when is None:
            db.session.add(ImportIssue(sync_run_id=run.id, tab=f"{short(source)} ({tab_ref})", row_number=rec.row_number,
                                       raw_name=rec.name[:200], raw_phone=rec.raw_phone[:80],
                                       reason=f"DATE '{rec.raw_date}' unreadable — imported with today's date"))
            stats["issues"] += 1
            when = now
        groups.setdefault(phone, Group(phone)).rows.append((source, when, rec, fp))
        sheet_rows.append((fp, tab_ref, phone))

    # 4. existing leads for these numbers, in one go
    existing = {}
    for chunk in _chunks(groups.keys()):
        for lead in db.session.execute(select(Lead).where(Lead.phone.in_(chunk))).scalars():
            existing[lead.phone] = lead

    rr = RoundRobin()
    ordered = sorted(groups.values(), key=lambda g: g.first_at or now)
    new_leads, touched = [], []  # touched: (lead, group, action, info)

    for g in ordered:
        lead = existing.get(g.phone)
        if lead is None:
            owner = rr.next()
            lead = Lead(name=g.first("name") or "Unknown", phone=g.phone, email=g.first("email") or None,
                        yoa=g.first("yoa") or None, stage=UNTOUCHED, owner_id=owner.id if owner else None,
                        assigned_at=now, first_enquiry_at=g.first_at, last_enquiry_at=g.last_at,
                        enquiry_count=len(g.rows), sources=g.sources, is_demo=g.phone in demo_phones)
            lead.owner = owner
            new_leads.append(lead)
            touched.append((lead, g, "new", {"owner": owner}))
            stats["new_leads"] += 1
            stats["merged"] += len(g.rows) - 1
            if owner is None:
                stats["unassigned"] += 1
            continue

        if lead.stage == OTHER:
            stats["skipped"] += 1
            touched.append((lead, g, "skip", {}))
            continue

        lead.enquiry_count += len(g.rows)
        lead.sources = list(OrderedDict.fromkeys((lead.sources or []) + g.sources))
        if g.last_at and (not lead.last_enquiry_at or g.last_at > lead.last_enquiry_at):
            lead.last_enquiry_at = g.last_at
        if not lead.email and g.first("email"):
            lead.email = g.first("email")
        if not lead.yoa and g.first("yoa"):
            lead.yoa = g.first("yoa")

        if lead.stage == UNTOUCHED:
            stats["merged"] += len(g.rows)
            touched.append((lead, g, "merge", {}))
        elif lead.stage in ALERT_STAGES:
            lead.repeat_unseen = True
            stats["repeat_alerts"] += 1
            touched.append((lead, g, "alert", {}))
        elif lead.stage in REOPEN_STAGES:
            prev_stage, prev_owner = lead.stage, lead.owner
            owner = rr.next()
            lead.stage = UNTOUCHED
            lead.owner_id = owner.id if owner else None
            lead.owner = owner
            lead.assigned_at = now
            lead.next_action_at = None
            lead.reminder_on = False
            lead.attempts = 0
            lead.repeat_unseen = False
            lead.reopened_at = now
            stats["reopened"] += 1
            touched.append((lead, g, "reopen", {"prev_stage": prev_stage, "prev_owner": prev_owner, "owner": owner}))

    rr.save()
    db.session.add_all(new_leads)
    db.session.flush()  # ids for new leads, one batched INSERT

    # 5. enquiries, timeline, fingerprints
    base = current_app.config["APP_BASE_URL"].rstrip("/")
    for lead, g, action, info in touched:
        via = " + ".join(short(s) for s in g.sources)
        on = fmt_date(g.last_at)
        if action != "skip":
            for source, when, _rec, _fp in g.rows:
                db.session.add(Enquiry(lead_id=lead.id, source=source, enquiry_at=when, sync_run_id=run.id))
        if action == "new":
            owner = info["owner"]
            log_activity(lead, "created", f"Created from {via}" + (f" · assigned to {owner.name} (round robin)" if owner else " · no agent in rotation"),
                         data={"sources": g.sources})
        elif action == "merge":
            log_activity(lead, "repeat", f"Enquired again via {via} on {on} · still Untouched, no change")
        elif action == "alert":
            log_activity(lead, "repeat", f"Repeat enquiry via {via} on {on} · owner alerted by email")
            if lead.owner and lead.owner.email:
                subject = f"Repeat enquiry: {lead.name} ({lead.stage})"
                body = (f"Hi {lead.owner.name},\n\n{lead.name}, one of your {lead.stage} leads, enquired again via {via} on {on}.\n"
                        f"This is enquiry number {lead.enquiry_count}.\n\nLast remark: {lead.last_remark or '—'}\n"
                        f"Open the lead: {base}/leads?lead={lead.id}\n\n— DBMCI CRM")
                alerts.append((lead.owner.email, subject, body, lead.id))
        elif action == "reopen":
            if lead.cal_owner_id:
                cal_cleanup.append(lead.id)
            po = info["prev_owner"].name if info["prev_owner"] else "nobody"
            no = info["owner"].name if info["owner"] else "nobody"
            log_activity(lead, "reopen", f"Reopened — re-enquired via {via} on {on}; previous stage: {info['prev_stage']}; "
                                         f"previous owner: {po}; now assigned to {no} (round robin)",
                         data={"prev_stage": info["prev_stage"]})
        elif action == "skip":
            log_activity(lead, "repeat", f"Enquired again via {via} on {on} · skipped (stage is Other)")

    lead_by_phone = {lead.phone: lead.id for lead, *_ in touched}
    for fp, tab_ref, phone in sheet_rows:
        db.session.add(SheetRow(fingerprint=fp, tab=str(tab_ref), lead_id=lead_by_phone.get(phone)))
    return stats
