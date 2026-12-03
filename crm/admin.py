import secrets

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, select

from .auth import full_access_required
from .extensions import db
from .models import (AGENT, MANAGER, OPS, ROLE_LABELS, SOURCE_LANDING, SOURCE_MARKETING, EmailLog, ImportIssue,
                     Lead, SyncRun, User, get_setting, set_setting)
from .sync import SyncBusy, run_sync

bp = Blueprint("admin", __name__)


# ---- sync -----------------------------------------------------------------------------------------
@bp.get("/sync")
@full_access_required
def sync_page():
    runs = db.session.execute(select(SyncRun).order_by(SyncRun.id.desc()).limit(30)).scalars().all()
    latest = runs[0] if runs else None
    issues = []
    if latest:
        issues = db.session.execute(select(ImportIssue).where(ImportIssue.sync_run_id == latest.id)
                                    .order_by(ImportIssue.id)).scalars().all()
    tabs = get_setting("source_tabs") or {}
    return render_template("sync.html", runs=runs, latest=latest, issues=issues,
                           configured=any(str(v).strip() for v in tabs.values()))


@bp.post("/sync/run")
@full_access_required
def sync_run():
    try:
        run = run_sync("manual", g.user)
    except SyncBusy:
        flash("A sync is already running. Give it a few seconds and refresh.", "error")
        return redirect(url_for(".sync_page"))
    if run.status == "ok":
        s = run.stats
        flash(f"Sync done: {s.get('new_leads', 0)} new leads, {s.get('reopened', 0)} reopened, "
              f"{s.get('merged', 0)} merged, {s.get('issues', 0)} import issues.")
    else:
        flash(f"Sync failed: {run.error}", "error")
    return redirect(url_for(".sync_page"))


# ---- team -----------------------------------------------------------------------------------------
def _temp_password():
    return "dbmci-" + secrets.token_urlsafe(6)


@bp.get("/team")
@full_access_required
def team_page():
    users = db.session.execute(select(User).order_by(User.rotation_order, User.id)).scalars().all()
    counts = dict(db.session.execute(select(Lead.owner_id, func.count()).group_by(Lead.owner_id)).all())
    agents = [u for u in users if u.active]
    return render_template("team.html", users=users, counts=counts, roles=ROLE_LABELS, agents=agents)


@bp.post("/team/add")
@full_access_required
def team_add():
    f = request.form
    email = f.get("email", "").strip().lower()
    name = f.get("name", "").strip()
    role = f.get("role") if f.get("role") in (MANAGER, OPS, AGENT) else AGENT
    if not name or "@" not in email:
        flash("Add a name and an email.", "error")
        return redirect(url_for(".team_page"))
    if db.session.execute(select(User).where(func.lower(User.email) == email)).scalar_one_or_none():
        flash("Someone already uses that email.", "error")
        return redirect(url_for(".team_page"))
    pw = _temp_password()
    order = (db.session.execute(select(func.max(User.rotation_order))).scalar() or 0) + 1
    u = User(name=name, email=email, role=role, in_rotation=(role != MANAGER), rotation_order=order,
             must_change_password=True)
    u.set_password(pw)
    db.session.add(u)
    db.session.commit()
    flash(f"Added {name}. Temporary password: {pw} — share it privately; they must change it on first login.", "secret")
    return redirect(url_for(".team_page"))


def _user(uid):
    u = db.session.get(User, uid)
    if not u:
        abort(404)
    return u


@bp.post("/team/<int:uid>/toggle")
@full_access_required
def team_toggle(uid):
    u = _user(uid)
    field = request.form.get("field")
    if field == "in_rotation":
        u.in_rotation = not u.in_rotation
        flash(f"{u.name} is now {'in' if u.in_rotation else 'out of'} the round robin.")
    elif field == "active":
        if u.id == g.user.id:
            flash("You can't deactivate yourself.", "error")
            return redirect(url_for(".team_page"))
        u.active = not u.active
        if not u.active:
            u.in_rotation = False
        flash(f"{u.name} is now {'active' if u.active else 'deactivated'}.")
    db.session.commit()
    return redirect(url_for(".team_page"))


@bp.post("/team/<int:uid>/role")
@full_access_required
def team_role(uid):
    u = _user(uid)
    role = request.form.get("role")
    if role in (MANAGER, OPS, AGENT) and u.id != g.user.id:
        u.role = role
        db.session.commit()
        flash(f"{u.name} is now {ROLE_LABELS[role]}.")
    return redirect(url_for(".team_page"))


@bp.post("/team/<int:uid>/reset-password")
@full_access_required
def team_reset(uid):
    u = _user(uid)
    pw = _temp_password()
    u.set_password(pw)
    u.must_change_password = True
    db.session.commit()
    flash(f"New temporary password for {u.name}: {pw} — share it privately.", "secret")
    return redirect(url_for(".team_page"))


@bp.post("/team/<int:uid>/move")
@full_access_required
def team_move(uid):
    users = db.session.execute(select(User).order_by(User.rotation_order, User.id)).scalars().all()
    idx = next(i for i, u in enumerate(users) if u.id == uid)
    j = idx - 1 if request.form.get("dir") == "up" else idx + 1
    if 0 <= j < len(users):
        users[idx], users[j] = users[j], users[idx]
    for i, u in enumerate(users):
        u.rotation_order = i
    db.session.commit()
    return redirect(url_for(".team_page"))


# ---- settings -------------------------------------------------------------------------------------
@bp.route("/settings", methods=["GET", "POST"])
@full_access_required
def settings_page():
    if request.method == "POST":
        section = request.form.get("section")
        f = request.form
        if section == "sources":
            tabs = {}
            for i in range(6):
                name, ref = f.get(f"src_name_{i}", "").strip(), f.get(f"src_tab_{i}", "").strip()
                if name:
                    tabs[name] = ref
            set_setting("source_tabs", tabs)
            set_setting("date_order", "MDY" if f.get("date_order") == "MDY" else "DMY")
        elif section == "closing":
            set_setting("closing_email_enabled", f.get("enabled") == "on")
            set_setting("closing_email_subject", f.get("subject", "").strip())
            set_setting("closing_email_body", f.get("body", "").strip())
        elif section == "demo":
            set_setting("demo_mask", f.get("demo_mask") == "on")
        elif section == "demo_leads":
            from datetime import date
            from .demo import schedule_demo_batch
            try:
                day, n = date.fromisoformat(f.get("demo_day", "")), max(1, min(90, int(f.get("n") or 30)))
            except ValueError:
                flash("Pick a date first.", "error")
                return redirect(url_for(".settings_page"))
            schedule_demo_batch(day, n)
            flash(f"{n} demo enquiries scheduled for {day.strftime('%d %b')}. They come in with the first sync on or after "
                  f"that day (the 10 AM auto-sync, or Pull now).")
            return redirect(url_for(".settings_page"))
        elif section == "demo_calls":
            from datetime import date
            from .demo import simulate_calling
            try:
                day = date.fromisoformat(f.get("demo_day", ""))
            except ValueError:
                flash("Pick a date first.", "error")
                return redirect(url_for(".settings_page"))
            c = simulate_calling(day)
            flash(f"Simulated calling on {c.pop('total')} demo leads from {day.strftime('%d %b')}: "
                  + ", ".join(f"{v} {k}" for k, v in c.items()) + ".")
            return redirect(url_for(".settings_page"))
        elif section == "demo_dates":
            from datetime import date
            from .demo import spread_followups
            try:
                day = date.fromisoformat(f.get("demo_day", ""))
            except ValueError:
                flash("Pick a date first.", "error")
                return redirect(url_for(".settings_page"))
            c = spread_followups(day)
            flash(f"Follow-up times moved for {c['total']} leads: {c['on_day']} due on {day.strftime('%d %b')}, "
                  f"{c['ahead']} in the days after, {c['overdue']} overdue.")
            return redirect(url_for(".settings_page"))
        db.session.commit()
        flash("Settings saved.")
        return redirect(url_for(".settings_page"))
    tabs = get_setting("source_tabs") or {SOURCE_MARKETING: "0", SOURCE_LANDING: "954242281"}
    rows = list(tabs.items()) + [("", "")] * max(0, 4 - len(tabs))
    emails = db.session.execute(select(EmailLog).order_by(EmailLog.id.desc()).limit(25)).scalars().all()
    return render_template("settings.html", tab_rows=rows, date_order=get_setting("date_order"),
                           closing_enabled=get_setting("closing_email_enabled"),
                           closing_subject=get_setting("closing_email_subject"),
                           closing_body=get_setting("closing_email_body"), mask=get_setting("demo_mask"),
                           demo_batches=get_setting("demo_batches") or [],
                           emails=emails)


@bp.post("/settings/import-history")
@full_access_required
def import_history_route():
    from .history_import import import_history
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".csv"):
        flash("Choose the call_history.csv file first.", "error")
        return redirect(url_for(".settings_page"))
    try:
        stats = import_history(f.read().decode("utf-8-sig"), g.user)
    except (ValueError, UnicodeDecodeError) as e:
        db.session.rollback()
        flash(f"Couldn't import: {e}", "error")
        return redirect(url_for(".settings_page"))
    flash(f"Old call sheet imported: {stats['updated']} leads brought in for the first time, {stats['refreshed']} updated "
          f"with new work, {stats['unchanged']} unchanged, {stats['worked_in_crm']} skipped because they were already "
          f"worked in the CRM, {stats['not_found']} rows had no matching lead (run Pull now first).")
    return redirect(url_for(".settings_page"))


@bp.post("/settings/test-email")
@full_access_required
def test_email():
    from .mailer import send_email
    ok = send_email(g.user.email, "DBMCI CRM test email",
                    "If you can read this, the CRM can send reminder and calendar emails.", kind="test")
    if ok:
        flash(f"Test email sent to {g.user.email}. Check the inbox (and Spam).")
    else:
        from .models import EmailLog
        last = db.session.execute(select(EmailLog).order_by(EmailLog.id.desc()).limit(1)).scalar_one()
        flash(f"Test email failed: {last.error}", "error")
    return redirect(url_for(".settings_page"))


@bp.post("/settings/test-calendar")
@full_access_required
def test_calendar():
    from datetime import timedelta
    from . import gscript
    from .timeutil import fmt_when, now_utc
    if not gscript.configured():
        flash("Google script isn't set up yet (GOOGLE_SCRIPT_URL / GOOGLE_SCRIPT_SECRET in Render).", "error")
        return redirect(url_for(".settings_page"))
    start = now_utc() + timedelta(minutes=10)
    try:
        info = gscript.call("ping")
        gscript.call("create_event", guest=g.user.email, title="DBMCI CRM test reminder",
                     start=start.isoformat(), end=(start + timedelta(minutes=15)).isoformat(),
                     description="Test event from the CRM. You can delete it.")
        flash(f"Test event created for {fmt_when(start)} by {info.get('account')} and sent to {g.user.email}. "
              "Check Google Calendar.")
    except gscript.ScriptError as e:
        flash(f"Calendar test failed: {e}", "error")
    return redirect(url_for(".settings_page"))
