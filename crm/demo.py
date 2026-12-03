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


# ---- demo enquiries ------------------------------------------------------------------------------
# Fresh enquiries that look like the real sheet. They go through the normal sync (round robin, de-dupe,
# enquiries, timeline) on or after their day, and are marked as demo leads so they can be cleared later.
FIRST = ["Aarav", "Aditi", "Akhil", "Ananya", "Anjali", "Arjun", "Ayesha", "Bhavana", "Deepak", "Divya", "Farhan", "Gayathri",
         "Harini", "Ishaan", "Jaya", "Karthik", "Keerthana", "Lakshmi", "Manoj", "Meghana", "Mohammed", "Nandini", "Nikhil",
         "Pooja", "Pranav", "Priya", "Rahul", "Ramya", "Rohit", "Sahana", "Sai", "Sandeep", "Sneha", "Sowmya", "Swathi",
         "Tanvi", "Tejas", "Varun", "Vidya", "Vishnu", "Yamini", "Zoya", "Abhinav", "Bhargav", "Chaitra", "Fathima",
         "Harsha", "Irfan", "Kavya", "Lohith", "Mounika", "Navya", "Pavan", "Rakesh", "Shruthi", "Sravani", "Tarun", "Vamsi"]
LAST = ["Reddy", "Nair", "Sharma", "Iyer", "Khan", "Patel", "Rao", "Menon", "Gupta", "Das", "Pillai", "Kumar", "Shetty",
        "Naidu", "Verma", "Joshi", "Hegde", "Bose", "Singh", "Krishnan", "Chowdary", "Varma", "Ahmed", "Mishra", "Kaur"]
YOA = ["2021"] * 16 + ["before_2018"] * 12 + ["2020"] * 10 + ["2019"] * 7 + ["2018"] * 7 + ["below_2018"] * 3 + ["2022"] * 3


def demo_rows(day: date, n: int, seed: int):
    """[(source, name, email, phone, yoa)] for one day: about 55% Marketing, 45% Landing."""
    from .models import SOURCE_LANDING, SOURCE_MARKETING
    rnd = random.Random(f"{day.isoformat()}-{seed}")
    rows, used = [], set()
    while len(rows) < n:
        first, last = rnd.choice(FIRST), rnd.choice(LAST)
        name = f"{'Dr ' if rnd.random() < 0.25 else ''}{first} {last}"
        if name in used:
            continue
        used.add(name)
        phone = str(rnd.choice("6789")) + "".join(str(rnd.randint(0, 9)) for _ in range(9))
        email = f"{first.lower()}{rnd.choice(['', '.', '_'])}{last.lower()}{rnd.randint(1, 999) if rnd.random() < 0.7 else ''}@gmail.com"
        landing = len(rows) % 20 >= 11  # 11 Marketing then 9 Landing per 20
        yoa = "" if landing and rnd.random() < 0.4 else rnd.choice(YOA)
        rows.append((SOURCE_LANDING if landing else SOURCE_MARKETING, name, email, phone, yoa))
    return rows


def due_demo_rows(today: date):
    """Rows of every scheduled demo batch whose day has come, grouped by source, as sheet records."""
    from .models import get_setting
    from .sheets import SheetRecord
    out = {}
    real = set(db.session.execute(select(Lead.phone).where(Lead.is_demo.is_(False))).scalars())
    for b in get_setting("demo_batches") or []:
        day = date.fromisoformat(b["day"])
        if day > today:
            continue
        for i, (source, name, email, phone, yoa) in enumerate(demo_rows(day, b["n"], b.get("seed", 1))):
            if phone in real:  # never touch a real lead
                continue
            out.setdefault(source, []).append(SheetRecord(tab="demo", row_number=100000 + i, name=name, raw_phone="91" + phone,
                                                          email=email, yoa=yoa, raw_date=day.strftime("%d-%b-%Y")))
    return out


def schedule_demo_batch(day: date, n: int):
    from .models import get_setting, set_setting
    batches = [b for b in (get_setting("demo_batches") or []) if b["day"] != day.isoformat()]
    batches.append({"day": day.isoformat(), "n": n, "seed": 1})
    set_setting("demo_batches", sorted(batches, key=lambda b: b["day"]))
    db.session.commit()
    return batches


# ---- a simulated day of calling on demo leads ------------------------------------------------------
PREFIX = {"Sathish": "sk-", "Siva": "S-", "Naveen": "n-"}
TEMPLATES = {
    DNP: ["{p} dnp", "{p} DNP", "{p} no incoming", "{p} switched off", "{p} busy, cut the call", "{p} not reachable"],
    INTERESTED: ["{p} int in Live 360 plan, wants fee details on WhatsApp, cb tmrw",
                 "{p} intern, preparing for NEET PG, interested in Live 360, will decide after talking to parents",
                 "{p} int in BTR, asked for EMI options, call tomorrow evening",
                 "{p} interested, free after OPD 4-5pm, will enrol by weekend"],
    CALLBACK: ["{p} in OPD, asked to call back after 4", "{p} driving, call back tomorrow morning",
               "{p} said call back post 6"],
    "Not Interested": ["{p} already enrolled with Marrow", "{p} looking for offline classes only",
                       "{p} not interested, was just browsing"],
}


def simulate_calling(day: date, seed=7):
    """Give the day's demo leads a realistic day of calls: remarks, stages and next follow-ups.
    Only demo leads first enquired on `day` and still Untouched are touched."""
    from .models import NOT_INTERESTED, UNTOUCHED, Activity
    rnd = random.Random(f"{day.isoformat()}-{seed}")
    start = datetime.combine(day, time(0, 0), tzinfo=IST)
    leads = db.session.execute(select(Lead).where(
        Lead.is_demo.is_(True), Lead.stage == UNTOUCHED,
        Lead.first_enquiry_at >= start, Lead.first_enquiry_at < start + timedelta(days=1)).order_by(Lead.id)
    ).unique().scalars().all()
    nxt = _workdays_after(day, 2)
    counts = {}
    for lead in leads:
        r = rnd.random()
        stage = (DNP if r < 0.42 else INTERESTED if r < 0.62 else CALLBACK if r < 0.74
                 else NOT_INTERESTED if r < 0.84 else UNTOUCHED)
        counts[stage] = counts.get(stage, 0) + 1
        if stage == UNTOUCHED:
            continue
        p = PREFIX.get(lead.owner.name if lead.owner else "", "")
        remark = rnd.choice(TEMPLATES[stage]).format(p=p).strip()
        at = datetime.combine(day, time(rnd.randint(11, 18), rnd.choice([5, 15, 25, 40, 50])), tzinfo=IST)
        uid = lead.owner_id
        db.session.add(Activity(lead_id=lead.id, user_id=uid, kind="stage", message=f"Moved Untouched → {stage}",
                                created_at=at, data={"from": UNTOUCHED, "to": stage}))
        db.session.add(Activity(lead_id=lead.id, user_id=uid, kind="remark", message=remark, created_at=at))
        lead.stage, lead.last_remark = stage, remark
        if stage == DNP:
            lead.attempts = 1
            lead.next_action_at = datetime.combine(nxt[0], rnd.choice(SLOTS), tzinfo=IST)
        elif stage in (INTERESTED, CALLBACK):
            lead.next_action_at = datetime.combine(nxt[0] if rnd.random() < 0.8 else nxt[1], rnd.choice(SLOTS), tzinfo=IST)
            db.session.add(Activity(lead_id=lead.id, user_id=uid, kind="next", created_at=at + timedelta(seconds=1),
                                    message=f"Next action set for {lead.next_action_at.strftime('%a %d %b, %I:%M %p')}"))
        else:
            lead.next_action_at = None
            if stage == NOT_INTERESTED and "Marrow" in remark:
                lead.tags = sorted(set((lead.tags or []) + ["competitor"]))
    db.session.commit()
    counts["total"] = len(leads)
    return counts
