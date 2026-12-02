import re
from datetime import date, datetime

from flask import Blueprint, Response, abort, flash, g, make_response, redirect, render_template, request, url_for
from sqlalchemy import and_, cast, func, or_, select, String
from sqlalchemy.orm import lazyload

from .extensions import db
from .gcal import sync_calendar
from .lead_service import Denied, Invalid, apply_update, can_edit, reassign, require_edit
from .models import (CALLBACK, FINISHED_STAGES, INTERESTED, SOURCE_LANDING, SOURCE_MARKETING, STAGES, UNTOUCHED,
                     Activity, Lead, SyncRun, User, count_query, log_activity)
from .phone import normalize_phone
from .timeutil import IST, ist_day_bounds, now_utc, parse_ist_input

bp = Blueprint("leads", __name__)
PAGE_SIZE = 50

VIEWS = [
    ("my", "My leads"), ("today", "Today's leads"), ("followups", "Follow-ups"), ("callbacks", "Callbacks"),
    ("overdue", "Overdue"), ("repeat", "Repeat enquiries"), ("all", "All leads"),
]
VIEW_KEYS = {k for k, _ in VIEWS}


# ---- query building -----------------------------------------------------------------------------
def team():
    return db.session.execute(select(User).where(User.active.is_(True)).order_by(User.rotation_order, User.name)).scalars().all()


def owner_scope(user, owner_param):
    """Returns (owner_id or None for everyone, label)."""
    if not user.full_access:
        return user.id, "My leads"
    if owner_param in (None, ""):
        owner_param = "me" if user.in_rotation else "all"
    if owner_param == "me":
        return user.id, "My leads"
    if owner_param == "all":
        return None, "Everyone's leads"
    try:
        u = db.session.get(User, int(owner_param))
    except ValueError:
        u = None
    if not u:
        return None, "Everyone's leads"
    return u.id, f"{u.name}'s leads"


def view_condition(view, owner_id):
    now = now_utc()
    today_start, today_end = ist_day_bounds()
    conds = []
    if view != "all" and owner_id is not None:
        conds.append(Lead.owner_id == owner_id)
    if view == "today":
        conds.append(Lead.assigned_at >= today_start)
    elif view == "followups":
        conds += [Lead.stage == INTERESTED, Lead.next_action_at < today_end]
    elif view == "callbacks":
        conds += [Lead.stage == CALLBACK, Lead.next_action_at < today_end]
    elif view == "overdue":
        conds += [Lead.next_action_at < now, Lead.stage.notin_(FINISHED_STAGES)]
    elif view == "repeat":
        conds.append(Lead.repeat_unseen.is_(True))
    return conds


def view_order(view):
    if view in ("followups", "callbacks", "overdue"):
        return [Lead.next_action_at.asc(), Lead.id]
    if view == "today":
        return [Lead.first_enquiry_at.asc().nulls_last(), Lead.id]
    return [Lead.last_enquiry_at.desc().nulls_last(), Lead.id.desc()]


def _parse_day(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def filter_conditions(args):
    conds, chips = [], []
    stages = [s for s in args.getlist("stage") if s in STAGES]
    if stages:
        conds.append(Lead.stage.in_(stages))
        chips.append(("Stage", ", ".join(stages), "stage"))
    source = args.get("source")
    if source in (SOURCE_MARKETING, SOURCE_LANDING):
        conds.append(Lead.sources.contains([source]))
        chips.append(("Source", source, "source"))
    d_from, d_to = _parse_day(args.get("from")), _parse_day(args.get("to"))
    if d_from:
        conds.append(Lead.last_enquiry_at >= ist_day_bounds(d_from)[0])
    if d_to:
        conds.append(Lead.last_enquiry_at < ist_day_bounds(d_to)[1])
    if d_from or d_to:
        label = f"{d_from.strftime('%-d %b') if d_from else '…'} – {d_to.strftime('%-d %b') if d_to else '…'}"
        chips.append(("Enquiry date", label, "dates"))
    q = (args.get("q") or "").strip()
    if q:
        digits = re.sub(r"\D", "", q)
        like = f"%{q}%"
        ors = [Lead.name.ilike(like), Lead.email.ilike(like)]
        if len(digits) >= 3:
            ors.append(Lead.phone.contains(digits[-10:]))
        conds.append(or_(*ors))
    return conds, chips


def build_query(user, args):
    view = args.get("view") if args.get("view") in VIEW_KEYS else "my"
    owner_id, owner_label = owner_scope(user, args.get("owner"))
    base = view_condition(view, owner_id)
    extra, chips = filter_conditions(args)
    stmt = select(Lead).where(and_(True, *base, *extra)).order_by(*view_order(view))
    return view, owner_id, owner_label, stmt, chips


def view_counts(owner_id):
    out = {}
    for key, _ in VIEWS:
        out[key] = count_query(select(Lead).options(lazyload(Lead.owner)).where(and_(True, *view_condition(key, owner_id))))
    return out


# ---- pages --------------------------------------------------------------------------------------
@bp.get("/leads")
def index():
    view, owner_id, owner_label, stmt, chips = build_query(g.user, request.args)
    total = count_query(stmt.options(lazyload(Lead.owner)))
    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    rows = db.session.execute(stmt.limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).unique().scalars().all()
    last_sync = db.session.execute(select(SyncRun).where(SyncRun.status == "ok").order_by(SyncRun.id.desc()).limit(1)).scalar_one_or_none()
    open_lead = request.args.get("lead", type=int)
    labels = dict(VIEWS)
    labels["my"] = owner_label if owner_id is not None or not g.user.full_access else "Everyone's leads"
    return render_template(
        "leads.html", rows=rows, view=view, views=VIEWS, labels=labels, counts=view_counts(owner_id), total=total,
        page=page, pages=pages, page_size=PAGE_SIZE, chips=chips, team=team(), owner_param=request.args.get("owner", ""),
        last_sync=last_sync, open_lead=open_lead, can_edit=can_edit, sources=[SOURCE_MARKETING, SOURCE_LANDING],
        now=now_utc(), finished=FINISHED_STAGES, show_owner=(view == "all" or owner_id is None),
    )


@bp.get("/leads/dial-list")
def dial_list():
    """Every lead in the current view (no limit) as 'Name - 9876543210', one per line."""
    _, _, _, stmt, _ = build_query(g.user, request.args)
    rows = db.session.execute(stmt.with_only_columns(Lead.name, Lead.phone)).all()
    body = "\n".join(f"{n} - {p}" for n, p in rows)
    resp = Response(body, mimetype="text/plain; charset=utf-8")
    resp.headers["X-Count"] = str(len(rows))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _lead_or_404(lead_id):
    lead = db.session.get(Lead, lead_id)
    if not lead:
        abort(404)
    return lead


def render_panel(lead, error=None, form=None, status=200, ai=None):
    acts = db.session.execute(select(Activity).where(Activity.lead_id == lead.id)
                              .order_by(Activity.created_at.desc(), Activity.id.desc()).limit(100)).scalars().all()
    html = render_template("partials/panel.html", lead=lead, acts=acts, editable=can_edit(g.user, lead),
                           error=error, form=form or {}, team=team(), ai=ai)
    return make_response(html, status)


@bp.get("/leads/<int:lead_id>/panel")
def panel(lead_id):
    lead = _lead_or_404(lead_id)
    if lead.repeat_unseen and lead.owner_id == g.user.id:
        lead.repeat_unseen = False
        db.session.commit()
    return render_panel(lead)


def _form_update_args():
    f = request.form
    try:
        next_at = parse_ist_input(f.get("next_at"))
    except ValueError:
        raise Invalid("That date and time isn't valid.")
    tags = f.getlist("tags") if "tags_present" in f else None
    return dict(stage=f.get("stage", ""), remark=f.get("remark", ""), next_at=next_at,
                reminder=f.get("reminder") == "on", tags=tags)


@bp.post("/leads/<int:lead_id>/update")
def update(lead_id):
    lead = _lead_or_404(lead_id)
    try:
        kw = _form_update_args()
        apply_update(lead, g.user, **kw)
    except Denied as e:
        return render_panel(lead, error=str(e), status=403)
    except Invalid as e:
        db.session.rollback()
        return render_panel(lead, error=str(e), form=request.form, status=422)
    resp = render_panel(lead)
    resp.headers["HX-Trigger"] = '{"leadSaved": {"msg": "Saved"}}'
    return resp


@bp.post("/leads/<int:lead_id>/details")
def details(lead_id):
    lead = _lead_or_404(lead_id)
    try:
        require_edit(g.user, lead)
    except Denied as e:
        return render_panel(lead, error=str(e), status=403)
    f = request.form
    name = f.get("name", "").strip()
    if not name:
        return render_panel(lead, error="Name can't be empty.", status=422)
    changed = []
    for attr, val in (("name", name), ("email", f.get("email", "").strip().lower() or None), ("yoa", f.get("yoa", "").strip() or None)):
        if getattr(lead, attr) != val:
            changed.append(attr)
            setattr(lead, attr, val)
    if g.user.full_access and f.get("phone"):
        phone = normalize_phone(f.get("phone"))
        if not phone:
            return render_panel(lead, error="That isn't a valid 10-digit Indian mobile number.", status=422)
        if phone != lead.phone:
            clash = db.session.execute(select(Lead.id).where(Lead.phone == phone)).scalar()
            if clash:
                return render_panel(lead, error=f"That number already belongs to lead #{clash}.", status=422)
            lead.phone = phone
            changed.append("phone")
    if changed:
        log_activity(lead, "edit", "Edited " + ", ".join(changed), g.user)
    db.session.commit()
    resp = render_panel(lead)
    resp.headers["HX-Trigger"] = '{"leadSaved": {"msg": "Details saved"}}'
    return resp


@bp.post("/leads/<int:lead_id>/reassign")
def reassign_one(lead_id):
    lead = _lead_or_404(lead_id)
    owner = db.session.get(User, request.form.get("owner_id", type=int) or 0)
    try:
        reassign(lead, g.user, owner)
        db.session.commit()
        sync_calendar(lead)
    except Denied as e:
        return render_panel(lead, error=str(e), status=403)
    resp = render_panel(lead)
    resp.headers["HX-Trigger"] = '{"leadSaved": {"msg": "Reassigned"}}'
    return resp


@bp.post("/leads/bulk-reassign")
def bulk_reassign():
    if not g.user.full_access:
        abort(403)
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
    owner = db.session.get(User, request.form.get("owner_id", type=int) or 0)
    if not ids or not owner:
        flash("Pick some leads and an agent first.", "error")
        return redirect(request.referrer or url_for(".index"))
    n = 0
    moved = []
    for lead in db.session.execute(select(Lead).where(Lead.id.in_(ids))).unique().scalars():
        if reassign(lead, g.user, owner, note="bulk"):
            n += 1
            moved.append(lead)
    db.session.commit()
    for lead in moved:
        sync_calendar(lead)
    flash(f"Reassigned {n} lead{'s' if n != 1 else ''} to {owner.name}.")
    return redirect(request.referrer or url_for(".index"))


@bp.post("/leads/<int:lead_id>/delete")
def delete(lead_id):
    if not g.user.full_access:
        abort(403)
    lead = _lead_or_404(lead_id)
    if lead.cal_owner_id:
        lead.reminder_on = False
        sync_calendar(lead)  # remove the event from the owner's calendar first
    db.session.delete(lead)
    db.session.commit()
    flash(f"Deleted {lead.name}.")
    resp = make_response("")
    resp.headers["HX-Trigger"] = '{"leadSaved": {"msg": "Deleted"}, "closePanel": true}'
    return resp


@bp.route("/leads/new", methods=["GET", "POST"])
def new():
    error, form = None, request.form
    if request.method == "POST":
        name = form.get("name", "").strip()
        phone = normalize_phone(form.get("phone"))
        owner = g.user
        if g.user.full_access and form.get("owner_id"):
            owner = db.session.get(User, int(form.get("owner_id"))) or g.user
        if not name:
            error = "Add the lead's name."
        elif not phone:
            error = "That isn't a valid 10-digit Indian mobile number."
        else:
            clash = db.session.execute(select(Lead).where(Lead.phone == phone)).unique().scalar_one_or_none()
            if clash:
                error = f"This number already exists: {clash.name} ({clash.stage}, {clash.owner.name if clash.owner else 'unassigned'})."
        if not error:
            now = now_utc()
            source = form.get("source") or "Manual entry"
            lead = Lead(name=name, phone=phone, email=(form.get("email") or "").strip().lower() or None,
                        yoa=form.get("yoa") or None, stage=UNTOUCHED, owner_id=owner.id, assigned_at=now,
                        first_enquiry_at=now, last_enquiry_at=now, enquiry_count=1, sources=[source])
            db.session.add(lead)
            db.session.flush()
            log_activity(lead, "created", f"Added by hand ({source}) · assigned to {owner.name}", g.user)
            db.session.commit()
            flash(f"Added {name}.")
            return redirect(url_for(".index", view="my", lead=lead.id))
    return render_template("lead_new.html", error=error, form=form, team=team(),
                           sources=[SOURCE_MARKETING, SOURCE_LANDING, "Manual entry"])


# ---- quick update (calling mode) --------------------------------------------------------------
@bp.get("/leads/quick")
def quick():
    view, owner_id, owner_label, stmt, chips = build_query(g.user, request.args)
    rows = db.session.execute(stmt.limit(300)).unique().scalars().all()
    total = count_query(stmt.options(lazyload(Lead.owner)))
    return render_template("quick.html", rows=rows, total=total, view=view, labels=dict(VIEWS), chips=chips,
                           can_edit=can_edit, back=url_for(".index", **request.args.to_dict(flat=False)))


@bp.post("/leads/<int:lead_id>/quick")
def quick_save(lead_id):
    lead = _lead_or_404(lead_id)
    error = None
    try:
        apply_update(lead, g.user, **_form_update_args())
    except (Denied, Invalid) as e:
        db.session.rollback()
        error = str(e)
    return render_template("partials/quick_row.html", lead=lead, editable=can_edit(g.user, lead),
                           error=error, saved=error is None, form=request.form if error else {})
