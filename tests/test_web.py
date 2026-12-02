from datetime import timedelta

from sqlalchemy import select

from crm.extensions import db
from crm.models import Lead, set_setting
from crm.sync import run_sync
from crm.timeutil import fmt_input, now_utc

from .conftest import login


def _two_leads(sheet):
    sheet.add("111", "01/12/2026", "Dr Naveen-lead", "9000000001")  # -> Naveen
    sheet.add("111", "01/12/2026", "Dr Siva-lead", "9000000002")  # -> Siva
    run_sync("manual", fetch=sheet)


def test_login_and_leads_page(app, team, sheet):
    _two_leads(sheet)
    c = app.test_client()
    assert c.get("/leads").status_code == 302
    login(c, "siva.chowdary@dbmi.edu.in")
    r = c.get("/leads")
    assert r.status_code == 200 and b"Dr Siva-lead" in r.data and b"Dr Naveen-lead" not in r.data
    r = c.get("/leads?view=all")
    assert b"Dr Naveen-lead" in r.data  # agents can see everyone's leads


def test_agent_blocked_from_editing_others_via_any_route(app, team, sheet):
    _two_leads(sheet)
    other = db.session.execute(select(Lead).where(Lead.phone == "9000000001")).unique().scalar_one()
    c = app.test_client()
    login(c, "siva.chowdary@dbmi.edu.in")
    assert c.post(f"/leads/{other.id}/update", data={"stage": "DNP"}).status_code == 403
    assert c.post(f"/leads/{other.id}/quick", data={"stage": "DNP"}).status_code == 200  # row shows the error
    assert c.post(f"/leads/{other.id}/details", data={"name": "x"}).status_code == 403
    assert c.post(f"/leads/{other.id}/reassign", data={"owner_id": 3}).status_code == 403
    assert c.post(f"/leads/{other.id}/delete").status_code == 403
    assert c.post(f"/leads/{other.id}/ai-fill", data={"remark": "x"}).status_code == 403
    assert c.get("/sync").status_code == 403 and c.get("/team").status_code == 403 and c.get("/insights").status_code == 403
    db.session.expire_all()
    assert db.session.get(Lead, other.id).stage == "Untouched"


def test_owner_updates_lead_and_panel_shows_history(app, team, sheet):
    _two_leads(sheet)
    mine = db.session.execute(select(Lead).where(Lead.phone == "9000000002")).unique().scalar_one()
    c = app.test_client()
    login(c, "siva.chowdary@dbmi.edu.in")
    when = fmt_input(now_utc() + timedelta(days=1))
    r = c.post(f"/leads/{mine.id}/update", data={"stage": "Callback", "remark": "in surgery", "next_at": when, "reminder": "on"})
    assert r.status_code == 200 and "leadSaved" in r.headers["HX-Trigger"]
    assert b"in surgery" in r.data and b"Moved Untouched" in r.data
    r = c.post(f"/leads/{mine.id}/update", data={"stage": "Interested"})
    assert r.status_code == 422 and b"needs a date" in r.data


def test_dial_list_copies_whole_view(app, team, sheet):
    for i in range(130):
        sheet.add("111", "01/12/2026", f"Dr {i}", f"90000{i:05d}")
    run_sync("manual", fetch=sheet)
    c = app.test_client()
    login(c, "naveen.kumar@dbmci.one")  # manager -> everyone
    r = c.get("/leads/dial-list?view=all")
    lines = r.data.decode().splitlines()
    assert r.headers["X-Count"] == "130" and len(lines) == 130
    assert lines[0].endswith(" - " + lines[0].split(" - ")[-1]) and len(lines[0].split(" - ")[-1]) == 10


def test_demo_mask_hides_numbers(app, team, sheet):
    _two_leads(sheet)
    set_setting("demo_mask", True)
    db.session.commit()
    c = app.test_client()
    login(c, "naveen.kumar@dbmci.one")
    r = c.get("/leads?view=all")
    assert b"90XXX XX001" in r.data and b"90000 00001" not in r.data
    assert b"Demo mask ON" in r.data


def test_manager_pages_render(app, team, sheet):
    _two_leads(sheet)
    c = app.test_client()
    login(c, "naveen.kumar@dbmci.one")
    for url in ("/sync", "/team", "/settings", "/insights", "/leads/quick?view=all", "/leads/new",
                "/leads?view=overdue", "/leads?view=all&stage=Untouched&source=Performance+Marketing&from=2026-11-01&to=2026-12-31&q=Dr"):
        assert c.get(url).status_code == 200, url
