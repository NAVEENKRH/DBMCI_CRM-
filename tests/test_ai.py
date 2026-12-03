"""AI features with a fake Claude client: checks our side (schemas in, parsing out, safe tools)."""
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select

import crm.ai as ai
from crm.extensions import db
from crm.lead_service import apply_update
from crm.models import CALLBACK, INTERESTED, Lead
from crm.sync import run_sync
from crm.timeutil import now_ist, now_utc

from .conftest import login


def tool_resp(name, data):
    return NS(stop_reason="tool_use", content=[NS(type="tool_use", name=name, input=data, id="t1",
                                                  model_dump=lambda **k: {"type": "tool_use", "name": name, "input": data, "id": "t1"})])


def text_resp(text):
    return NS(stop_reason="end_turn", content=[NS(type="text", text=text,
                                                  model_dump=lambda **k: {"type": "text", "text": text})])


@pytest.fixture()
def leads(app, team, sheet):
    for i in range(6):
        sheet.add("111" if i % 2 else "222", "01/12/2026", f"Dr {i}", f"900000000{i}")
    run_sync("manual", fetch=sheet)
    return {l.phone: l for l in db.session.execute(select(Lead)).unique().scalars()}


def test_ai_fill_parses_and_never_saves(app, leads, monkeypatch):
    seen = {}
    tomorrow4 = (now_ist() + timedelta(days=1)).replace(hour=16, minute=0).strftime("%Y-%m-%dT%H:%M")

    def fake_call(**kw):
        seen.update(kw)
        return tool_resp("fill_lead_update", {"stage": "Callback", "next_action_local": tomorrow4, "reminder": True,
                                              "clean_remark": "Busy in OPD; call tomorrow 4 PM. Fee concern.", "tags": ["fees", "busy", "bogus"]})
    monkeypatch.setattr(ai, "_call", fake_call)
    lead = leads["9000000000"]
    out = ai.ai_fill("busy in OPD call tomorrow after 4 fee is high", lead)
    assert out == {"stage": "Callback", "next_at": tomorrow4, "reminder": True,
                   "remark": "Busy in OPD; call tomorrow 4 PM. Fee concern.", "tags": ["fees", "busy"]}
    assert "9000000000" not in str(seen["messages"])  # phone never sent
    assert seen["tool_choice"] == {"type": "auto"}
    db.session.refresh(lead)
    assert lead.stage == "Untouched"  # nothing saved


def test_ai_fill_drops_past_times(app, leads, monkeypatch):
    past = (now_ist() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    monkeypatch.setattr(ai, "_call", lambda **kw: tool_resp("fill_lead_update", {
        "stage": "DNP", "next_action_local": past, "reminder": True, "clean_remark": "x", "tags": []}))
    out = ai.ai_fill("did not pick", leads["9000000000"])
    assert out["next_at"] == "" and out["reminder"] is False


def test_ai_fill_route_prefills_panel(app, leads, monkeypatch):
    monkeypatch.setattr(ai, "ai_fill", lambda remark, lead: {"stage": "Interested", "next_at": "2030-01-01T16:00",
                                                             "reminder": True, "remark": "Wants rank booster", "tags": ["fees"]})
    import crm.ai_views as views
    monkeypatch.setattr(views, "ai_fill", ai.ai_fill)
    c = app.test_client()
    login(c, "naveen.kumar@dbmi.edu.in")
    lead = leads["9000000000"]  # Naveen's
    r = c.post(f"/leads/{lead.id}/ai-fill", data={"remark": "wants rank booster"})
    assert r.status_code == 200 and b"AI filled" in r.data and b"2030-01-01T16:00" in r.data and b"Wants rank booster" in r.data


def test_insight_tools_return_correct_numbers(app, team, leads):
    l1, l2 = leads["9000000000"], leads["9000000001"]
    apply_update(l1, l1.owner, INTERESTED, "fee is high", now_utc() - timedelta(hours=2))  # overdue
    apply_update(l2, l2.owner, CALLBACK, "call evening", now_utc() + timedelta(hours=2))
    ctx = app.test_request_context()
    ctx.push()
    assert ai.run_tool("count_leads", {"stages": ["Interested"]})["count"] == 1
    assert ai.run_tool("count_leads", {"only_overdue": True})["count"] == 1
    by = ai.run_tool("leads_by_stage", {})["by_stage"]
    assert by["Untouched"] == 4 and by["Callback"] == 1
    agents = {a["agent"]: a for a in ai.run_tool("agent_summary", {})["agents"]}
    assert agents[l1.owner.name]["overdue"] == 1 and set(agents) == {"Naveen", "Siva", "Sathish"}
    listed = ai.run_tool("list_leads", {"agent": l2.owner.name})["leads"]
    assert all("phone" not in x and "email" not in x for x in listed)
    found = ai.run_tool("search_remarks", {"text": "fee"})["remarks"]
    assert len(found) == 1 and found[0]["remark"] == "fee is high"
    ctx.pop()


def test_insights_chat_runs_tools_then_answers(app, team, leads, monkeypatch):
    calls = iter([tool_resp("count_leads", {"stages": ["Untouched"]}), text_resp("**6** leads are untouched.")])
    sent = []
    monkeypatch.setattr(ai, "_call", lambda **kw: sent.append(kw) or next(calls))
    with app.test_request_context():
        answer = ai.ask_insights("how many untouched?")
    assert answer == "**6** leads are untouched."
    tool_result = sent[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and '"count": 6' in tool_result["content"]


def test_summary_saves_and_maps_names(app, team, leads, monkeypatch):
    l1 = leads["9000000000"]
    apply_update(l1, l1.owner, INTERESTED, "fee is high, wants EMI", now_utc() + timedelta(days=1))
    monkeypatch.setattr(ai, "_call", lambda **kw: tool_resp("save_summary", {
        "headline": "Fees are the main blocker", "top_objections": [{"objection": "Fees", "count": 1,
        "examples": ["fee is high"], "talking_points": ["Offer EMI"]}], "loss_reasons": [],
        "at_risk": [{"lead_id": l1.id, "why": "fee unresolved"}, {"lead_id": 99999, "why": "ghost"}]}))
    s = ai.generate_summary(days=7, user=team["Manager"])
    assert s.remark_count == 1 and s.content["at_risk"] == [{"lead_id": l1.id, "why": "fee unresolved", "name": l1.name}]
    c = app.test_client()
    login(c, "naveen.kumar@dbmci.one")
    r = c.get("/insights")
    assert b"Fees are the main blocker" in r.data and b"Offer EMI" in r.data


def test_ai_unavailable_without_key(app, leads):
    with pytest.raises(ai.AIUnavailable):
        ai.ai_fill("call tomorrow", leads["9000000000"])


def test_ai_fill_nudges_when_model_answers_in_text(app, leads, monkeypatch):
    calls = iter([text_resp("Sure, here is the update..."),
                  tool_resp("fill_lead_update", {"stage": "DNP", "next_action_local": None, "reminder": False,
                                                 "clean_remark": "Did not pick up.", "tags": []})])
    monkeypatch.setattr(ai, "_call", lambda **kw: next(calls))
    assert ai.ai_fill("dnp", leads["9000000000"])["stage"] == "DNP"
