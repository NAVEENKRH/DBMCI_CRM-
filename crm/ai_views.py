import html
from datetime import date

import markdown as md
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from markupsafe import Markup
from sqlalchemy import select

from .ai import AIUnavailable, ai_fill, ask_insights, generate_summary, objection_tag_counts
from .auth import full_access_required
from .extensions import db
from .lead_service import can_edit
from .models import AiSummary, Lead

bp = Blueprint("ai", __name__)


def render_md(text):
    # escape first: model output is never trusted as HTML
    return Markup(md.markdown(html.escape(text or ""), extensions=["tables", "sane_lists"]))


@bp.post("/leads/<int:lead_id>/ai-fill")
def fill(lead_id):
    from .leads import render_panel
    lead = db.session.get(Lead, lead_id) or abort(404)
    mode = request.form.get("mode", "panel")
    if not can_edit(g.user, lead):
        abort(403)
    try:
        out = ai_fill(request.form.get("remark", ""), lead)
        form = {"stage": out["stage"], "remark": out["remark"], "next_at": out["next_at"],
                "reminder": "on" if out["reminder"] else "", "tags": out["tags"]}
        err, ai = None, out
    except AIUnavailable as e:
        form, err, ai = request.form, str(e), None
    if mode == "quick":
        return render_template("partials/quick_row.html", lead=lead, editable=True, error=err, saved=False, form=form, ai=ai)
    return render_panel(lead, error=err, form=form, ai=ai)


@bp.get("/insights")
@full_access_required
def insights():
    summaries = db.session.execute(select(AiSummary).order_by(AiSummary.id.desc()).limit(15)).scalars().all()
    sel = request.args.get("summary", type=int)
    current = next((s for s in summaries if s.id == sel), summaries[0] if summaries else None)
    return render_template("insights.html", summaries=summaries, current=current, tags=objection_tag_counts(),
                           today=date.today().isoformat())


@bp.post("/insights/ask")
@full_access_required
def ask():
    q = request.form.get("q", "").strip()
    try:
        answer, error = render_md(ask_insights(q)), None
    except AIUnavailable as e:
        answer, error = None, str(e)
    return render_template("partials/chat_turn.html", q=q, answer=answer, error=error)


@bp.post("/insights/summary")
@full_access_required
def summary():
    try:
        d_from = date.fromisoformat(request.form.get("from")) if request.form.get("from") else None
        d_to = date.fromisoformat(request.form.get("to")) if request.form.get("to") else None
    except ValueError:
        flash("Those dates aren't valid.", "error")
        return redirect(url_for(".insights"))
    try:
        s = generate_summary(date_from=d_from, date_to=d_to, user=g.user)
    except AIUnavailable as e:
        flash(str(e), "error")
        return redirect(url_for(".insights"))
    return redirect(url_for(".insights", summary=s.id))
