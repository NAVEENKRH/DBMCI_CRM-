import json
import secrets

import click
from sqlalchemy import delete, func, select

from .extensions import db
from .models import AGENT, MANAGER, OPS, UNTOUCHED, Lead, User, log_activity
from .phone import normalize_phone
from .timeutil import now_utc

TEAM = [
    # name, email, role, in_rotation
    ("Manager", "naveen.kumar@dbmci.one", MANAGER, False),
    ("Naveen", "naveen.kumar@dbmi.edu.in", OPS, True),
    ("Siva", "siva.chowdary@dbmi.edu.in", AGENT, True),
    ("Sathish", "sathesh.kannan@dbmi.edu.in", AGENT, True),
]
DEMO_NAMES = ["DEMO – Dr. Aarav Kulkarni", "DEMO – Dr. Meera Pillai", "DEMO – Dr. Rohan Desai",
              "DEMO – Dr. Kavya Shetty", "DEMO – Dr. Imran Qureshi"]


def register_cli(app):
    @app.cli.command("seed")
    def seed():
        """Create the four team accounts (skips any that exist). Prints one-time passwords."""
        for order, (name, email, role, rot) in enumerate(TEAM):
            if db.session.execute(select(User).where(func.lower(User.email) == email)).scalar_one_or_none():
                click.echo(f"exists   {email}")
                continue
            pw = "dbmci-" + secrets.token_urlsafe(6)
            u = User(name=name, email=email, role=role, in_rotation=rot, rotation_order=order, must_change_password=True)
            u.set_password(pw)
            db.session.add(u)
            click.echo(f"created  {email:32} {role:8} temporary password: {pw}")
        db.session.commit()

    @app.cli.command("sync")
    def sync_cmd():
        """Pull new rows from the Google Sheet (the 10 AM cron runs this)."""
        from .sync import SyncBusy, run_sync
        try:
            run = run_sync("schedule")
        except SyncBusy:
            click.echo("another sync is running; skipped")
            return
        click.echo(json.dumps({"status": run.status, "stats": run.stats, "error": run.error}))
        if run.status != "ok":
            raise SystemExit(1)

    @app.cli.command("ai-summary")
    @click.option("--days", default=7)
    def ai_summary_cmd(days):
        """Generate the objection & pattern summary (cron, every evening)."""
        from .ai import AIUnavailable, generate_summary
        try:
            s = generate_summary(days=days, trigger="schedule")
            click.echo(f"summary #{s.id} from {s.remark_count} remarks")
        except AIUnavailable as e:
            click.echo(f"skipped: {e}")

    @app.cli.command("seed-demo")
    @click.option("--numbers", default=None, help="Comma-separated phone numbers (default: DEMO_NUMBERS env var)")
    @click.option("--owner", default="naveen.kumar@dbmi.edu.in")
    def seed_demo(numbers, owner):
        """Add up to 5 clearly labelled DEMO leads with colleagues' numbers, for the live dial demo."""
        raw = numbers or app.config["DEMO_NUMBERS"]
        phones = [p for p in (normalize_phone(x) for x in raw.split(",")) if p]
        if not phones:
            raise click.UsageError("Give --numbers or set DEMO_NUMBERS (comma-separated 10-digit mobiles).")
        u = db.session.execute(select(User).where(func.lower(User.email) == owner.lower())).scalar_one()
        now = now_utc()
        for name, phone in zip(DEMO_NAMES, phones):
            lead = db.session.execute(select(Lead).where(Lead.phone == phone)).unique().scalar_one_or_none()
            if lead:
                click.echo(f"exists {phone} ({lead.name})")
                continue
            lead = Lead(name=name, phone=phone, stage=UNTOUCHED, owner_id=u.id, assigned_at=now, first_enquiry_at=now,
                        last_enquiry_at=now, sources=["Performance Marketing"], is_demo=True, yoa="2026")
            db.session.add(lead)
            db.session.flush()
            log_activity(lead, "created", f"Demo lead · assigned to {u.name}")
            click.echo(f"added  {name} {phone}")
        db.session.commit()

    @app.cli.command("clear-demo")
    def clear_demo():
        """Delete every DEMO lead."""
        n = db.session.execute(delete(Lead).where(Lead.is_demo.is_(True))).rowcount
        db.session.commit()
        click.echo(f"deleted {n} demo leads")
