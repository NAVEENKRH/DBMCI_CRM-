"""Demo prep: move follow-up and callback times so the CRM looks like a live working day on the demo date.

Only next-action times change. Stages, owners and remarks stay as they are, nothing is logged to the
timeline and no calendar invites go out.
"""
import random
from datetime import date, datetime, time, timedelta

from sqlalchemy import or_, select

from .extensions import db
from .models import BUY_LATER, CALLBACK, DNP, INTERESTED, Lead
from .timeutil import IST

SLOTS = [time(h, m) for h in range(10, 19) for m in (0, 30)]  # 10:00 AM – 6:30 PM


def _at(day, rnd):
    return datetime.combine(day, rnd.choice(SLOTS), tzinfo=IST)


def _workdays_after(day, n):
    out, d = [], day
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() != 6:  # skip Sundays
            out.append(d)
    return out


def spread_followups(demo_day: date, on_day=0.6, overdue=0.1, seed=4):
    """Leads due before demo_day (or Interested/Callback with no time) get new times:
    ~60% on demo_day, ~10% just overdue (the two days before), the rest over the next 7 working days.
    Leads already due after demo_day keep their time."""
    rnd = random.Random(seed)
    start = datetime.combine(demo_day, time(0, 0), tzinfo=IST)
    leads = db.session.execute(select(Lead).where(
        Lead.stage.in_([INTERESTED, CALLBACK, DNP, BUY_LATER]),
        or_(Lead.next_action_at < start,
            (Lead.next_action_at.is_(None)) & Lead.stage.in_([INTERESTED, CALLBACK])),
    ).order_by(Lead.id)).unique().scalars().all()
    before = [demo_day - timedelta(days=1), demo_day - timedelta(days=2)]
    ahead = _workdays_after(demo_day, 7)
    counts = {"on_day": 0, "ahead": 0, "overdue": 0}
    for lead in leads:
        if lead.stage == DNP:  # DNP retries: mostly today, rest tomorrow
            bucket = "on_day" if rnd.random() < 0.7 else "ahead"
        else:
            r = rnd.random()
            bucket = "overdue" if r < overdue else "on_day" if r < overdue + on_day else "ahead"
        if bucket == "on_day":
            lead.next_action_at = _at(demo_day, rnd)
        elif bucket == "overdue":
            lead.next_action_at = _at(rnd.choice(before), rnd)
        else:
            days = ahead[:2] if lead.stage == DNP else ahead
            lead.next_action_at = _at(rnd.choice(days), rnd)
        counts[bucket] += 1
    db.session.commit()
    counts["total"] = len(leads)
    return counts
