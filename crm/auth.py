import time
from functools import wraps

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import func, select

from .extensions import db
from .models import User

bp = Blueprint("auth", __name__)

_FAILS = {}  # (ip, email) -> [timestamps]; per-process login throttle
MAX_FAILS, WINDOW = 8, 15 * 60


def load_user():
    uid = session.get("uid")
    g.user = None
    if uid:
        user = db.session.get(User, uid)
        if user and user.active and session.get("pwv") == user.password_hash[-16:]:
            g.user = user
        else:
            session.clear()


def full_access_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not g.user or not g.user.full_access:
            abort(403)
        return f(*a, **kw)
    return wrapper


def _throttled(key):
    now = time.time()
    hits = [t for t in _FAILS.get(key, []) if now - t < WINDOW]
    _FAILS[key] = hits
    return len(hits) >= MAX_FAILS


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("leads.index"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        key = (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0], email)
        if _throttled(key):
            error = "Too many attempts. Wait 15 minutes and try again."
        else:
            user = db.session.execute(select(User).where(func.lower(User.email) == email)).scalar_one_or_none()
            if user and user.active and user.check_password(pw):
                session.clear()
                session.permanent = True
                session["uid"] = user.id
                session["pwv"] = user.password_hash[-16:]
                _FAILS.pop(key, None)
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("leads.index"))
            _FAILS.setdefault(key, []).append(time.time())
            error = "That email and password don't match."
    return render_template("login.html", error=error)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/change-password", methods=["GET", "POST"])
def change_password():
    error = None
    if request.method == "POST":
        current = request.form.get("current", "")
        new = request.form.get("new", "")
        confirm = request.form.get("confirm", "")
        if not g.user.check_password(current):
            error = "Your current password is wrong."
        elif len(new) < 10:
            error = "Use at least 10 characters."
        elif new != confirm:
            error = "The two new passwords don't match."
        elif new == current:
            error = "Choose a password different from the temporary one."
        else:
            g.user.set_password(new)
            g.user.must_change_password = False
            db.session.commit()
            session["pwv"] = g.user.password_hash[-16:]
            flash("Password changed.")
            return redirect(url_for("leads.index"))
    return render_template("change_password.html", error=error)
