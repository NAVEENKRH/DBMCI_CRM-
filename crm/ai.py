"""Claude-powered features. Phone numbers and email addresses are never sent to the API."""
import json
import logging
import re
from datetime import date, datetime, timedelta

from flask import current_app, url_for
from sqlalchemy import and_, func, select

from .extensions import db
from .models import (CALLBACK, FINISHED_STAGES, INTERESTED, LOST, NOT_INTERESTED, SOURCE_SHORT, STAGES, Activity,
                     AiSummary, Lead, User)
from .timeutil import IST, fmt_when, ist_day_bounds, now_ist, now_utc, to_ist

log = logging.getLogger(__name__)

OBJECTION_TAGS = ["fees", "timing", "busy", "competitor", "not_now", "family_decision", "course_doubt",
                  "already_enrolled", "location", "exam_attempt", "other"]


class AIUnavailable(Exception):
    pass


def _client(timeout=60):
    key = current_app.config["ANTHROPIC_API_KEY"]
    if not key:
        raise AIUnavailable("AI is not set up yet (ANTHROPIC_API_KEY missing).")
    import anthropic
    return anthropic.Anthropic(api_key=key, timeout=timeout, max_retries=1)


def _model():
    return current_app.config["ANTHROPIC_MODEL"]


def _call(timeout=60, **kw):
    try:
        return _client(timeout).messages.create(model=_model(), **kw)
    except AIUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("Claude API call failed: %s", e)
        raise AIUnavailable("The AI service didn't respond. Try again in a moment — everything else still works.") from e


def _call_tool(name, messages, timeout=60, **kw):
    """Ask Claude to answer by calling one tool. Uses tool_choice=auto (forced tool choice
    isn't available on every model) and nudges once if it answers in text instead."""
    resp = _call(timeout=timeout, tool_choice={"type": "auto"}, messages=messages, **kw)
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use" and block.name == name:
            return block.input
    retry = messages + [{"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content] or "…"},
                        {"role": "user", "content": f"Now call the {name} tool with your answer. Do not reply in text."}]
    resp = _call(timeout=timeout, tool_choice={"type": "auto"}, messages=retry, **kw)
    return _tool_input(resp, name)


def _tool_input(resp, name):
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use" and block.name == name:
            return block.input
    raise AIUnavailable("The AI gave an unexpected answer. Try again.")


# ---- 8a. AI fill -------------------------------------------------------------------------------
FILL_TOOL = {
    "name": "fill_lead_update",
    "description": "Fill the CRM lead update form from the agent's free-text call remark.",
    "input_schema": {
        "type": "object",
        "properties": {
            "stage": {"type": "string", "enum": STAGES},
            "next_action_local": {"type": ["string", "null"],
                                  "description": "Next call time in IST as YYYY-MM-DDTHH:MM, or null if none."},
            "reminder": {"type": "boolean", "description": "True if the agent should get an email reminder at that time."},
            "clean_remark": {"type": "string", "description": "One short, clear sentence for the CRM history."},
            "tags": {"type": "array", "items": {"type": "string", "enum": OBJECTION_TAGS}},
        },
        "required": ["stage", "next_action_local", "reminder", "clean_remark", "tags"],
    },
}

FILL_SYSTEM = """You help inside-sales agents at DBMCI (medical entrance/PG exam coaching; leads are doctors) log calls.
Turn the agent's rough remark into a structured CRM update. Stages:
- Untouched: not yet called.
- DNP: did not pick up / switched off / not reachable / busy tone.
- Callback: an UNQUALIFIED lead who asked to be called back later (no buying intent shown yet).
- Interested: a QUALIFIED lead who wants to buy and is in follow-up (asked about fees, batches, enrolment).
- Not Interested: clearly declined.
- Buy Later: wants it, but not now (next year, after results, after exam).
- Closed: paid / enrolled (converted). Lost: was in the pipeline and is now gone. Other: wrong number, not a doctor, invalid.
Rules: Interested and Callback MUST have next_action_local. Resolve relative times ("tomorrow after 4", "Friday evening",
"next week") against the current IST time given; "evening" = 18:00, "morning" = 10:00, "afternoon" = 15:00, "after X" = X:00;
never pick a time in the past. Suggest reminder=true whenever a specific time was promised. Tags only for objections
actually mentioned. Keep clean_remark factual, under 20 words, in English."""


def ai_fill(remark, lead):
    remark = (remark or "").strip()
    if len(remark) < 3:
        raise AIUnavailable("Type a remark first, then press AI fill.")
    now = now_ist()
    ctx = (f"Current IST time: {now.strftime('%A %d %B %Y, %H:%M')}.\n"
           f"Lead's current stage: {lead.stage}. DNP attempts so far: {lead.attempts}. "
           f"Times enquired: {lead.enquiry_count}.\n\nAgent's remark:\n{remark}")
    out = _call_tool("fill_lead_update", [{"role": "user", "content": ctx}], max_tokens=800,
                     system=FILL_SYSTEM + "\nAlways answer by calling the fill_lead_update tool.", tools=[FILL_TOOL])
    nxt = out.get("next_action_local")
    if nxt:
        try:
            dt = datetime.fromisoformat(nxt[:16]).replace(tzinfo=IST)
            if dt < now - timedelta(minutes=5):
                dt = None
        except ValueError:
            dt = None
        nxt = dt.strftime("%Y-%m-%dT%H:%M") if dt else None
    stage = out.get("stage") if out.get("stage") in STAGES else lead.stage
    return {"stage": stage, "next_at": nxt or "", "reminder": bool(out.get("reminder")) and bool(nxt),
            "remark": (out.get("clean_remark") or remark).strip(),
            "tags": [t for t in out.get("tags", []) if t in OBJECTION_TAGS]}


# ---- 8b. Insights chat: safe read-only tools ---------------------------------------------------
FILTER_PROPS = {
    "stages": {"type": "array", "items": {"type": "string", "enum": STAGES}},
    "agent": {"type": "string", "description": "Agent first name, e.g. Siva, Sathish, Naveen"},
    "source": {"type": "string", "enum": ["Performance Marketing", "Page Landing"]},
    "enquiry_from": {"type": "string", "description": "YYYY-MM-DD, IST"},
    "enquiry_to": {"type": "string", "description": "YYYY-MM-DD, IST, inclusive"},
    "min_enquiries": {"type": "integer"},
    "only_overdue": {"type": "boolean"},
    "tag": {"type": "string", "enum": OBJECTION_TAGS},
}
TOOLS = [
    {"name": "count_leads", "description": "Count leads matching filters.",
     "input_schema": {"type": "object", "properties": FILTER_PROPS}},
    {"name": "leads_by_stage", "description": "Lead counts per stage for leads matching filters.",
     "input_schema": {"type": "object", "properties": FILTER_PROPS}},
    {"name": "agent_summary",
     "description": "Per-agent workload and outcomes. Optional date range (IST, inclusive) limits activity counts "
                    "(calls logged, closings) to that period; pipeline counts are current.",
     "input_schema": {"type": "object", "properties": {"date_from": {"type": "string"}, "date_to": {"type": "string"}}}},
    {"name": "list_leads", "description": "List up to 25 leads matching filters (no contact details).",
     "input_schema": {"type": "object", "properties": {**FILTER_PROPS, "limit": {"type": "integer"},
                                                        "order": {"type": "string", "enum": ["next_action", "newest", "most_enquiries"]}}}},
    {"name": "search_remarks", "description": "Find call remarks containing words, optionally in a date range.",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string"}, "date_from": {"type": "string"},
                                                        "date_to": {"type": "string"}, "limit": {"type": "integer"}},
                      "required": ["text"]}},
]


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _agent(name):
    if not name:
        return None
    return db.session.execute(select(User).where(func.lower(User.name).like(name.strip().lower() + "%"))).scalars().first()


def _filters(a):
    conds, args = [], {}
    if a.get("stages"):
        conds.append(Lead.stage.in_([s for s in a["stages"] if s in STAGES]))
        args["stage"] = a["stages"]
    if a.get("agent"):
        u = _agent(a["agent"])
        conds.append(Lead.owner_id == (u.id if u else -1))
        if u:
            args["owner"] = u.id
    if a.get("source"):
        conds.append(Lead.sources.contains([a["source"]]))
        args["source"] = a["source"]
    if _d(a.get("enquiry_from")):
        conds.append(Lead.last_enquiry_at >= ist_day_bounds(_d(a["enquiry_from"]))[0])
        args["from"] = a["enquiry_from"]
    if _d(a.get("enquiry_to")):
        conds.append(Lead.last_enquiry_at < ist_day_bounds(_d(a["enquiry_to"]))[1])
        args["to"] = a["enquiry_to"]
    if a.get("min_enquiries"):
        conds.append(Lead.enquiry_count >= int(a["min_enquiries"]))
    if a.get("only_overdue"):
        conds += [Lead.next_action_at < now_utc(), Lead.stage.notin_(FINISHED_STAGES)]
    if a.get("tag"):
        conds.append(Lead.tags.contains([a["tag"]]))
    return conds, args


def _view_url(args, overdue=False):
    params = {"view": "overdue" if overdue else "all", **args}
    if "owner" in params and not overdue:
        params["view"] = "my"
    return url_for("leads.index", **params)


def run_tool(name, a):
    a = a or {}
    if name in ("count_leads", "leads_by_stage", "list_leads"):
        conds, args = _filters(a)
        where = and_(True, *conds)
        url = _view_url(args, a.get("only_overdue"))
        if name == "count_leads":
            return {"count": db.session.execute(select(func.count()).select_from(Lead).where(where)).scalar(), "view_url": url}
        if name == "leads_by_stage":
            rows = db.session.execute(select(Lead.stage, func.count()).where(where).group_by(Lead.stage)).all()
            return {"by_stage": {s: c for s, c in rows}, "view_url": url}
        order = {"newest": Lead.last_enquiry_at.desc().nulls_last(), "most_enquiries": Lead.enquiry_count.desc(),
                 }.get(a.get("order"), Lead.next_action_at.asc().nulls_last())
        limit = max(1, min(25, int(a.get("limit") or 15)))
        leads = db.session.execute(select(Lead).where(where).order_by(order).limit(limit)).unique().scalars().all()
        return {"view_url": url, "leads": [{
            "id": l.id, "name": l.name, "stage": l.stage, "owner": l.owner.name if l.owner else None,
            "next_action": fmt_when(l.next_action_at) or None, "enquiries": l.enquiry_count, "attempts": l.attempts,
            "sources": [SOURCE_SHORT.get(s, s) for s in l.sources], "last_remark": l.last_remark, "tags": l.tags,
            "url": url_for("leads.index", view="all", lead=l.id)} for l in leads]}
    if name == "agent_summary":
        d_from, d_to = _d(a.get("date_from")), _d(a.get("date_to"))
        start = ist_day_bounds(d_from)[0] if d_from else None
        end = ist_day_bounds(d_to)[1] if d_to else None
        out = []
        now = now_utc()
        for u in db.session.execute(select(User).where(User.active.is_(True), User.in_rotation.is_(True))).scalars():
            per = dict(db.session.execute(select(Lead.stage, func.count()).where(Lead.owner_id == u.id).group_by(Lead.stage)).all())
            overdue = db.session.execute(select(func.count()).select_from(Lead).where(
                Lead.owner_id == u.id, Lead.next_action_at < now, Lead.stage.notin_(FINISHED_STAGES))).scalar()
            q = select(func.count()).select_from(Activity).where(Activity.user_id == u.id, Activity.kind.in_(["stage", "remark"]))
            qc = select(func.count()).select_from(Activity).where(Activity.user_id == u.id, Activity.kind == "stage",
                                                                   Activity.message.like("%→ Closed"))
            if start:
                q, qc = q.where(Activity.created_at >= start), qc.where(Activity.created_at >= start)
            if end:
                q, qc = q.where(Activity.created_at < end), qc.where(Activity.created_at < end)
            out.append({"agent": u.name, "pipeline_by_stage": per, "total_leads": sum(per.values()), "overdue": overdue,
                        "updates_logged_in_period": db.session.execute(q).scalar(),
                        "closed_in_period": db.session.execute(qc).scalar(),
                        "overdue_url": url_for("leads.index", view="overdue", owner=u.id)})
        return {"agents": out, "period": {"from": a.get("date_from"), "to": a.get("date_to")}}
    if name == "search_remarks":
        conds = [Activity.kind == "remark", Activity.message.ilike(f"%{a.get('text', '')}%")]
        if _d(a.get("date_from")):
            conds.append(Activity.created_at >= ist_day_bounds(_d(a["date_from"]))[0])
        if _d(a.get("date_to")):
            conds.append(Activity.created_at < ist_day_bounds(_d(a["date_to"]))[1])
        limit = max(1, min(40, int(a.get("limit") or 20)))
        rows = db.session.execute(select(Activity, Lead.name, Lead.stage).join(Lead, Lead.id == Activity.lead_id)
                                  .where(*conds).order_by(Activity.created_at.desc()).limit(limit)).all()
        return {"remarks": [{"lead": n, "lead_stage": s, "remark": act.message, "by": act.user.name if act.user else None,
                             "when": fmt_when(act.created_at), "url": url_for("leads.index", view="all", lead=act.lead_id)}
                            for act, n, s in rows]}
    return {"error": f"unknown tool {name}"}


CHAT_SYSTEM = """You are the insights assistant inside DBMCI's inside-sales CRM. The manager asks questions in plain English.
Always get numbers by calling the tools; never invent or estimate figures. Today (IST) is {today}.
Stages: Untouched, DNP, Interested (qualified, follow-up), Callback (unqualified, call back), Not Interested, Buy Later,
Closed (converted), Lost, Other. Agents in the round robin: {agents}.
Answer briefly in Markdown: lead with the direct answer, then a small table if it helps. When a tool returns a view_url
or url, link to it like [open in CRM](url). Do not mention tools, JSON or SQL."""


def ask_insights(question, history=None):
    question = (question or "").strip()
    if not question:
        raise AIUnavailable("Ask a question first.")
    agents = ", ".join(u.name for u in db.session.execute(select(User).where(User.in_rotation.is_(True))).scalars())
    system = CHAT_SYSTEM.format(today=now_ist().strftime("%A %d %B %Y"), agents=agents or "none")
    messages = []
    for q, a in (history or [])[-3:]:
        messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
    messages.append({"role": "user", "content": question})
    for _ in range(6):
        resp = _call(max_tokens=1500, system=system, tools=TOOLS, messages=messages)
        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]})
        results = []
        for b in resp.content:
            if getattr(b, "type", None) == "tool_use":
                try:
                    out = run_tool(b.name, b.input)
                except Exception as e:  # noqa: BLE001
                    db.session.rollback()
                    out = {"error": str(e)}
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str)})
        messages.append({"role": "user", "content": results})
    return "That question needed too many steps. Try asking it in a narrower way."


# ---- 8c. Objection & pattern summary ---------------------------------------------------------
SUMMARY_TOOL = {
    "name": "save_summary",
    "description": "Save the objection and pattern summary.",
    "input_schema": {
        "type": "object",
        "properties": {
            "headline": {"type": "string", "description": "One-sentence takeaway for the manager."},
            "top_objections": {"type": "array", "items": {"type": "object", "properties": {
                "objection": {"type": "string"}, "count": {"type": "integer"},
                "examples": {"type": "array", "items": {"type": "string"}, "description": "1-2 short example remarks"},
                "talking_points": {"type": "array", "items": {"type": "string"}}},
                "required": ["objection", "count", "examples", "talking_points"]}},
            "loss_reasons": {"type": "array", "items": {"type": "object", "properties": {
                "reason": {"type": "string"}, "count": {"type": "integer"}}, "required": ["reason", "count"]}},
            "at_risk": {"type": "array", "items": {"type": "object", "properties": {
                "lead_id": {"type": "integer"}, "why": {"type": "string"}}, "required": ["lead_id", "why"]}},
        },
        "required": ["headline", "top_objections", "loss_reasons", "at_risk"],
    },
}
SUMMARY_SYSTEM = """You analyse call remarks from DBMCI's inside-sales team (leads are doctors preparing for medical exams).
Find the real objections and patterns. Count how many DIFFERENT leads raised each objection (counts must be supported by
the remarks given). Rank objections by count, at most 6. For each, give 1-2 short example remarks (trim to under 15 words)
and 2-3 practical talking points an agent could use on the next call. loss_reasons covers leads now Lost or Not Interested.
at_risk: Interested or Callback leads that look likely to slip (overdue, gone quiet, objection unresolved), at most 8,
using the lead_id given. Be concrete and brief."""
BATCH = 900
# Remarks that only say the call didn't connect carry no objection information.
NO_CONTACT = re.compile(r"(dnp|busy|switch|swtch|no incoming|not reachable|out of network|hung|disconn|not picking|"
                        r"not answering|rnr|ringing|wrong num|^\W*\w{0,3}\W*(so|cb|wa)?\W*$)", re.I)


def generate_summary(days=7, date_from=None, date_to=None, user=None, trigger="manual"):
    d_to = date_to or now_ist().date()
    d_from = date_from or (d_to - timedelta(days=days - 1))
    start, end = ist_day_bounds(d_from)[0], ist_day_bounds(d_to)[1]
    rows = db.session.execute(
        select(Activity.lead_id, Activity.message, Activity.created_at, Lead.stage, Lead.next_action_at, Lead.tags)
        .join(Lead, Lead.id == Activity.lead_id)
        .where(Activity.kind == "remark", Activity.created_at >= start, Activity.created_at < end)
        .order_by(Activity.lead_id, Activity.created_at)
    ).all()
    if not rows:
        raise AIUnavailable(f"No call remarks between {d_from:%d %b} and {d_to:%d %b} to summarise yet.")
    now = now_utc()
    rows = [r for r in rows if not NO_CONTACT.search(r[1] or "")]
    if not rows:
        raise AIUnavailable("Only 'did not pick up' type remarks in that period — nothing to analyse yet.")
    lines = []
    for lead_id, msg, at, stage, nxt, tags in rows[-2700:]:
        overdue = " OVERDUE" if nxt and nxt < now and stage not in FINISHED_STAGES else ""
        lines.append(f"[lead {lead_id} | now {stage}{overdue} | {to_ist(at):%d %b}] {msg[:300]}")

    partials = []
    for i in range(0, len(lines), BATCH):
        chunk = "\n".join(lines[i:i + BATCH])
        partials.append(_call_tool(
            "save_summary", [{"role": "user", "content": f"Remarks from {d_from:%d %b} to {d_to:%d %b %Y}:\n{chunk}"}],
            timeout=150, max_tokens=4000, system=SUMMARY_SYSTEM + "\nAlways answer by calling the save_summary tool.",
            tools=[SUMMARY_TOOL]))
    if len(partials) == 1:
        content = partials[0]
    else:
        content = _call_tool(
            "save_summary", [{"role": "user", "content": json.dumps(partials)}], timeout=150, max_tokens=4000,
            system=SUMMARY_SYSTEM + "\nYou are merging partial summaries of separate batches: add counts for the same "
                                    "objection together. Always answer by calling the save_summary tool.",
            tools=[SUMMARY_TOOL])

    ids = [r.get("lead_id") for r in content.get("at_risk", [])]
    names = dict(db.session.execute(select(Lead.id, Lead.name).where(Lead.id.in_(ids))).all()) if ids else {}
    content["at_risk"] = [{**r, "name": names.get(r.get("lead_id"), "Unknown lead")} for r in content.get("at_risk", [])
                          if r.get("lead_id") in names]
    s = AiSummary(date_from=d_from, date_to=d_to, trigger=trigger, user_id=user.id if user else None,
                  remark_count=len(rows), content=content)
    db.session.add(s)
    db.session.commit()
    return s


# ---- shared helpers for the AI page -------------------------------------------------------------
def objection_tag_counts():
    rows = db.session.execute(select(func.jsonb_array_elements_text(Lead.tags).label("t"), func.count())
                              .where(Lead.stage.in_([INTERESTED, CALLBACK, LOST, NOT_INTERESTED]))
                              .group_by("t").order_by(func.count().desc())).all()
    return rows
