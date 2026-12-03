from datetime import timedelta

import pytest
from sqlalchemy import select

from crm.extensions import db
from crm.lead_service import Denied, Invalid, apply_update, maybe_send_closing_email
from crm.models import (CALLBACK, CLOSED, DNP, INTERESTED, OTHER, UNTOUCHED, Activity, EmailLog, ImportIssue, Lead,
                        set_setting)
from crm.phone import display_phone, normalize_phone
from crm.sheets import parse_sheet_date
from crm.sync import run_sync
from crm.timeutil import IST, now_utc


def lead(phone):
    return db.session.execute(select(Lead).where(Lead.phone == phone)).unique().scalar_one()


# ---- phone ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("9845012873", "9845012873"), ("+91 98450 12873", "9845012873"), ("91-9845012873", "9845012873"),
    ("09845012873", "9845012873"), ("(984) 501-2873", "9845012873"), ("9845012873.0", "9845012873"),
    ("+919845012873", "9845012873"), ("12345", None), ("5845012873", None), ("", None), (None, None),
    ("98450128731", None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


def test_display_phone():
    assert display_phone("9845012873") == "98450 12873"
    assert display_phone("9845012873", masked=True) == "98XXX XX873"


def test_dates_day_first_never_swapped():
    d = parse_sheet_date("02/12/2026", "DMY")
    assert (d.day, d.month) == (2, 12)
    d = parse_sheet_date("1/12/2026 14:30:00", "DMY")
    assert (d.day, d.month, d.hour) == (1, 12, 14)
    assert parse_sheet_date("12/02/2026", "MDY").day == 2
    assert parse_sheet_date("garbage", "DMY") is None
    assert parse_sheet_date("2026-12-02", "DMY").day == 2


# ---- sync: new leads, merging, round robin -------------------------------------------------------
def test_new_leads_round_robin_and_merge_across_sources(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    sheet.add("111", "01/12/2026", "Dr B", "9000000002")
    sheet.add("222", "01/12/2026", "Dr A again", "+91 90000 00001")  # same number, other source
    sheet.add("222", "01/12/2026", "Dr C", "9000000003")
    sheet.add("222", "01/12/2026", "Dr D", "9000000004")
    run = run_sync("manual", fetch=sheet)
    assert run.status == "ok", run.error
    assert run.stats["new_leads"] == 4 and run.stats["merged"] == 1
    a = lead("9000000001")
    assert a.sources == ["Performance Marketing", "Page Landing"] and a.enquiry_count == 2
    owners = [lead(p).owner.name for p in ("9000000001", "9000000002", "9000000003", "9000000004")]
    assert owners == ["Naveen", "Siva", "Sathish", "Naveen"]


def test_rerun_processes_nothing_twice(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)
    run = run_sync("manual", fetch=sheet)
    assert run.stats["new_rows"] == 0 and run.stats["new_leads"] == 0
    assert lead("9000000001").enquiry_count == 1


def test_round_robin_carries_on_and_skips_out_of_rotation(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)  # -> Naveen
    team["Siva"].in_rotation = False
    db.session.commit()
    sheet.add("111", "02/12/2026", "Dr B", "9000000002")
    sheet.add("111", "02/12/2026", "Dr C", "9000000003")
    run_sync("manual", fetch=sheet)
    assert lead("9000000002").owner.name == "Sathish"
    assert lead("9000000003").owner.name == "Naveen"


def test_invalid_numbers_become_import_issues(app, team, sheet):
    sheet.add("111", "01/12/2026", "Bad", "12345")
    sheet.add("111", "01/12/2026", "Empty", "")
    sheet.add("111", "01/12/2026", "Good", "9000000001")
    run = run_sync("manual", fetch=sheet)
    assert run.stats["issues"] == 2 and run.stats["new_leads"] == 1
    assert db.session.query(ImportIssue).count() == 2
    run2 = run_sync("manual", fetch=sheet)
    assert run2.stats["issues"] == 0  # reported once, not every day


# ---- sync: re-entry rules -------------------------------------------------------------------------
def _seed(sheet, stage, team, phone="9000000001"):
    sheet.add("111", "01/12/2026", "Dr A", phone)
    run_sync("manual", fetch=sheet)
    l = lead(phone)
    if stage != UNTOUCHED:
        l.stage = stage
        l.next_action_at = now_utc() + timedelta(days=1) if stage in (INTERESTED, CALLBACK) else None
        db.session.commit()
    sheet.add("222", "03/12/2026", "Dr A", phone)  # comes in again from the other source
    return l


def test_reentry_untouched_merges(app, team, sheet):
    _seed(sheet, UNTOUCHED, team)
    run = run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    assert run.stats["new_leads"] == 0 and run.stats["merged"] == 1
    assert l.stage == UNTOUCHED and l.owner.name == "Naveen" and l.enquiry_count == 2
    assert set(l.sources) == {"Performance Marketing", "Page Landing"}


@pytest.mark.parametrize("stage", [INTERESTED, CALLBACK])
def test_reentry_interested_or_callback_alerts_owner(app, team, sheet, stage):
    _seed(sheet, stage, team)
    run = run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    assert run.stats["repeat_alerts"] == 1
    assert l.stage == stage and l.owner.name == "Naveen" and l.repeat_unseen and l.enquiry_count == 2
    log = db.session.execute(select(EmailLog).where(EmailLog.kind == "repeat")).scalar_one()
    assert log.to == "naveen.kumar@dbmi.edu.in"  # SMTP not configured in tests -> logged as skipped


@pytest.mark.parametrize("stage", [DNP, "Not Interested", "Buy Later", CLOSED, "Lost"])
def test_reentry_reopens_to_next_agent(app, team, sheet, stage):
    _seed(sheet, stage, team)
    run = run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    assert run.stats["reopened"] == 1 and run.stats["new_leads"] == 0
    assert l.stage == UNTOUCHED and l.owner.name == "Siva"  # next in rotation after Naveen
    assert l.reopened_at is not None and l.next_action_at is None
    msgs = [a.message for a in db.session.execute(select(Activity).where(Activity.lead_id == l.id)).scalars()]
    assert any(m.startswith("Reopened") and f"previous stage: {stage}" in m and "previous owner: Naveen" in m for m in msgs)
    assert db.session.query(Lead).count() == 1  # never a duplicate record


def test_reentry_other_is_skipped(app, team, sheet):
    _seed(sheet, OTHER, team)
    run = run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    assert run.stats["skipped"] == 1 and l.stage == OTHER and l.enquiry_count == 1


# ---- updates + permissions -------------------------------------------------------------------------
def test_agent_cannot_edit_others_lead(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")  # -> Naveen
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    with pytest.raises(Denied):
        apply_update(l, team["Siva"], DNP)
    apply_update(l, team["Manager"], DNP)  # manager can
    assert l.stage == DNP and l.attempts == 1


def test_interested_needs_time_and_lost_needs_reason(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    with pytest.raises(Invalid):
        apply_update(l, team["Naveen"], INTERESTED)
    db.session.rollback()
    with pytest.raises(Invalid):
        apply_update(l, team["Naveen"], "Lost")
    db.session.rollback()
    apply_update(l, team["Naveen"], INTERESTED, "wants rank booster", now_utc() + timedelta(hours=2), reminder=True)
    assert l.reminder_on and l.next_action_at


def test_google_calendar_invites_follow_the_lead(app, team, sheet, monkeypatch):
    import crm.gcal as gcal
    sent = []
    monkeypatch.setattr(gcal, "send_email", lambda to, subject, body, **kw: sent.append((to, kw["calendar"][1], kw["calendar"][0])) or True)
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    t1 = now_utc() + timedelta(hours=3)
    apply_update(l, team["Naveen"], CALLBACK, "call evening", t1, reminder=False)
    assert sent == []  # opt-in only
    apply_update(l, team["Naveen"], CALLBACK, "", t1, reminder=True)
    assert [(s[0], s[1]) for s in sent] == [("naveen.kumar@dbmi.edu.in", "REQUEST")]
    assert "BEGIN:VEVENT" in sent[0][2] and l.cal_uid in sent[0][2] and "9000000001" in sent[0][2]
    apply_update(l, team["Naveen"], CALLBACK, "", t1, reminder=True)
    assert len(sent) == 1  # nothing changed -> no new email
    apply_update(l, team["Naveen"], CALLBACK, "", t1 + timedelta(hours=1), reminder=True)
    assert sent[-1][1] == "REQUEST" and "SEQUENCE:2" in sent[-1][2]  # moved, same event
    from crm.lead_service import reassign
    from crm.gcal import sync_calendar
    reassign(l, team["Manager"], team["Siva"])
    db.session.commit()
    sync_calendar(l)
    assert [(s[0], s[1]) for s in sent[-2:]] == [("naveen.kumar@dbmi.edu.in", "CANCEL"), ("siva.chowdary@dbmi.edu.in", "REQUEST")]
    apply_update(l, team["Siva"], CLOSED, "paid")
    assert sent[-1][:2] == ("siva.chowdary@dbmi.edu.in", "CANCEL") and l.cal_owner_id is None


def test_closing_email_off_by_default_and_once(app, team, sheet):
    sheet.add("111", "01/12/2026", "Dr A", "9000000001", email="a@example.com")
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    apply_update(l, team["Naveen"], CLOSED, "paid")
    assert db.session.query(EmailLog).filter_by(kind="closing").count() == 0
    set_setting("closing_email_enabled", True)
    db.session.commit()
    maybe_send_closing_email(l)  # SMTP not configured -> logged as skipped, not marked sent
    assert db.session.query(EmailLog).filter_by(kind="closing").count() == 1
    assert l.closing_email_sent_at is None


def test_history_import_sets_owner_stage_remarks_once(app, team, sheet):
    from crm.history_import import import_history
    sheet.add("111", "01/11/2026", "Dr A", "919000000001")
    sheet.add("111", "02/11/2026", "Dr B", "9000000002")
    run_sync("manual", fetch=sheet)
    csv_text = ("phone,owner,stage,reason,fu,remarks,enquiry_date\n"
                "919000000001,Sathish,Interested,,2026-12-05T11:00,sk- dnp || sk- wants rank booster,2026-11-01\n"
                "9000000002,Siva,Other,Already a pro user,,,2026-11-02\n"
                "9999999999,Siva,DNP,,,x,2026-11-02\n")
    stats = import_history(csv_text, team["Naveen"])
    assert stats == {"rows": 3, "updated": 2, "refreshed": 0, "unchanged": 0, "worked_in_crm": 0,
                     "not_found": 1, "unknown_owner": 0}
    a, b = lead("9000000001"), lead("9000000002")
    assert a.owner.name == "Sathish" and a.stage == INTERESTED and a.next_action_at and a.attempts == 1
    assert a.last_remark == "sk- wants rank booster" and b.stage == OTHER and b.last_remark == "Already a pro user"
    assert import_history(csv_text, team["Naveen"])["unchanged"] == 2
    # a newer export: one more call on A, A moved to Callback; B unchanged
    newer = csv_text.replace("Interested,,2026-12-05T11:00,sk- dnp || sk- wants rank booster",
                             "Callback,,2026-12-06T16:00,sk- dnp || sk- wants rank booster || sk- asked to call sat 4pm")
    stats = import_history(newer, team["Naveen"])
    assert stats["refreshed"] == 1 and stats["unchanged"] == 1
    a = lead("9000000001")
    assert a.stage == CALLBACK and a.last_remark == "sk- asked to call sat 4pm"
    assert a.next_action_at.astimezone(IST).hour == 16
    assert db.session.query(Activity).filter_by(lead_id=a.id, kind="remark").count() == 3
    # once someone works the lead in the CRM, the old sheet no longer overwrites it
    apply_update(a, team["Sathish"], INTERESTED, "spoke, will pay monday", a.next_action_at, False, [])
    again = newer.replace("sat 4pm", "sat 4pm || sk- dnp")
    assert import_history(again, team["Naveen"])["worked_in_crm"] == 1
    assert lead("9000000001").stage == INTERESTED


def test_calendar_via_google_script(app, team, sheet, monkeypatch):
    import crm.gscript as gs
    calls = []
    def fake(action, **kw):
        calls.append((action, kw))
        return {"ok": True, "id": "evt123@google.com"}
    monkeypatch.setattr(gs, "call", fake)
    app.config.update(GOOGLE_SCRIPT_URL="https://script.example", GOOGLE_SCRIPT_SECRET="s")
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    t1 = now_utc() + timedelta(hours=3)
    apply_update(l, team["Naveen"], CALLBACK, "call evening", t1, reminder=True)
    assert calls[-1][0] == "create_event" and calls[-1][1]["guest"] == "naveen.kumar@dbmi.edu.in"
    assert l.cal_uid == "evt123@google.com" and l.cal_owner_id == team["Naveen"].id
    apply_update(l, team["Naveen"], CALLBACK, "", t1 + timedelta(hours=1), reminder=True)
    assert calls[-1][0] == "update_event" and calls[-1][1]["id"] == "evt123@google.com"
    apply_update(l, team["Naveen"], CLOSED, "paid")
    assert calls[-1] == ("delete_event", {"id": "evt123@google.com"}) and l.cal_owner_id is None


def test_failed_calendar_is_retried_on_next_save(app, team, sheet, monkeypatch):
    import crm.gscript as gs
    state = {"fail": True}
    def fake(action, **kw):
        if state["fail"]:
            raise gs.ScriptError("Google script said: boom")
        return {"ok": True, "id": "evt9@google.com"}
    monkeypatch.setattr(gs, "call", fake)
    app.config.update(GOOGLE_SCRIPT_URL="https://script.example", GOOGLE_SCRIPT_SECRET="s")
    sheet.add("111", "01/12/2026", "Dr A", "9000000001")
    run_sync("manual", fetch=sheet)
    l = lead("9000000001")
    t1 = now_utc() + timedelta(hours=3)
    apply_update(l, team["Naveen"], CALLBACK, "x", t1, reminder=True)
    assert l.cal_owner_id is None
    state["fail"] = False
    apply_update(l, team["Naveen"], CALLBACK, "", t1, reminder=True)
    assert l.cal_owner_id == team["Naveen"].id and l.cal_uid == "evt9@google.com"


def test_demo_spread_followups(app, team, sheet):
    from datetime import date, datetime
    from crm.demo import spread_followups
    for i in range(30):
        sheet.add("111", "01/11/2026", f"Dr {i}", f"90000001{i:02d}")
    run_sync("manual", fetch=sheet)
    leads = db.session.query(Lead).order_by(Lead.id).all()
    old = datetime(2026, 11, 20, 11, 0, tzinfo=IST)
    for i, l in enumerate(leads):
        l.stage = [INTERESTED, CALLBACK, DNP][i % 3]
        l.next_action_at = old if i % 5 else None
    keep = leads[0]
    keep.next_action_at = datetime(2026, 12, 20, 11, 0, tzinfo=IST)
    db.session.commit()
    c = spread_followups(date(2026, 12, 4))
    assert c["total"] == 27 and c["on_day"] > c["ahead"] > 0
    days = [l.next_action_at.astimezone(IST).date() for l in leads[1:] if l.next_action_at]
    assert all(date(2026, 12, 2) <= d <= date(2026, 12, 14) for d in days)
    assert keep.next_action_at.astimezone(IST).date() == date(2026, 12, 20)
    assert all(l.stage in (INTERESTED, CALLBACK, DNP) for l in leads)


def test_demo_batch_arrives_with_sync_and_simulated_calls(app, team, sheet, monkeypatch):
    from datetime import date
    import crm.demo as demo
    from crm.timeutil import now_utc as _now
    today = _now().astimezone(IST).date()
    demo.schedule_demo_batch(today, 30)
    demo.schedule_demo_batch(today + timedelta(days=1), 30)  # not yet due
    run = run_sync("manual", fetch=sheet)
    assert run.status == "ok" and run.stats["new_leads"] == 30
    leads = db.session.query(Lead).all()
    assert all(l.is_demo for l in leads)
    per = {}
    for l in leads:
        per[l.owner.name] = per.get(l.owner.name, 0) + 1
    assert sorted(per.values()) == [10, 10, 10]
    assert run_sync("manual", fetch=sheet).stats["new_leads"] == 0  # processed once
    c = demo.simulate_calling(today)
    assert c["total"] == 30 and c.get(DNP, 0) > 0
    sk = [l for l in leads if l.owner.name == "Sathish" and l.stage != UNTOUCHED]
    assert all(l.last_remark.startswith("sk-") for l in sk)
