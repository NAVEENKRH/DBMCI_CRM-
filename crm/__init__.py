import logging

from flask import Flask, g, jsonify, redirect, request, session, url_for

from .config import Config
from .extensions import csrf, db, migrate


def create_app(config_overrides=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    db.init_app(app)
    migrate.init_app(app, db, directory=str(app.root_path + "/../migrations"))
    csrf.init_app(app)

    from . import models  # noqa: F401  (register tables)
    from .admin import bp as admin_bp
    from .ai_views import bp as ai_bp
    from .auth import bp as auth_bp, load_user
    from .cli import register_cli
    from .leads import bp as leads_bp
    from .templating import register_templating

    app.register_blueprint(auth_bp)
    app.register_blueprint(leads_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(ai_bp)
    register_templating(app)
    register_cli(app)

    PUBLIC = {"auth.login", "static", "healthz"}

    @app.before_request
    def _auth():
        load_user()
        if request.endpoint in PUBLIC or request.endpoint is None:
            return None
        if g.user is None:
            if request.headers.get("HX-Request"):
                resp = jsonify(error="signed out")
                resp.headers["HX-Redirect"] = url_for("auth.login")
                return resp, 401
            return redirect(url_for("auth.login", next=request.full_path))
        if g.user.must_change_password and request.endpoint not in {"auth.change_password", "auth.logout"}:
            return redirect(url_for("auth.change_password"))
        return None

    @app.get("/healthz")
    def healthz():
        db.session.execute(db.text("SELECT 1"))
        return {"ok": True}

    @app.get("/")
    def index():
        return redirect(url_for("leads.index"))

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    @app.teardown_appcontext
    def _cleanup(exc):
        db.session.remove()

    _ = session
    return app
