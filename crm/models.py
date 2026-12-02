from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError
from sqlalchemy import Index, func
from sqlalchemy.dialects.postgresql import JSONB

from .extensions import db
from .timeutil import now_utc

_ph = PasswordHasher()

# ---- vocabulary -------------------------------------------------------------
UNTOUCHED, DNP, INTERESTED, CALLBACK = "Untouched", "DNP", "Interested", "Callback"
NOT_INTERESTED, BUY_LATER, CLOSED, LOST, OTHER = "Not Interested", "Buy Later", "Closed", "Lost", "Other"
STAGES = [UNTOUCHED, DNP, INTERESTED, CALLBACK, NOT_INTERESTED, BUY_LATER, CLOSED, LOST, OTHER]
STAGES_NEEDING_TIME = {INTERESTED, CALLBACK}
STAGES_NEEDING_REASON = {LOST, OTHER}
REOPEN_STAGES = {DNP, NOT_INTERESTED, BUY_LATER, CLOSED, LOST}
ALERT_STAGES = {INTERESTED, CALLBACK}
FINISHED_STAGES = {CLOSED, LOST, OTHER, NOT_INTERESTED}

MANAGER, OPS, AGENT = "manager", "ops", "agent"
ROLE_LABELS = {MANAGER: "Manager", OPS: "Operations", AGENT: "Agent"}

SOURCE_MARKETING = "Performance Marketing"
SOURCE_LANDING = "Page Landing"
SOURCE_SHORT = {SOURCE_MARKETING: "Marketing", SOURCE_LANDING: "Landing"}


class TimestampMixin:
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now_utc)


class User(TimestampMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(160), nullable=False, unique=True)
    role = db.Column(db.String(16), nullable=False, default=AGENT)
    password_hash = db.Column(db.String(255), nullable=False)
    must_change_password = db.Column(db.Boolean, nullable=False, default=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    in_rotation = db.Column(db.Boolean, nullable=False, default=False)
    rotation_order = db.Column(db.Integer, nullable=False, default=0)

    def set_password(self, pw):
        self.password_hash = _ph.hash(pw)

    def check_password(self, pw):
        try:
            return _ph.verify(self.password_hash, pw)
        except (VerifyMismatchError, InvalidHashError):
            return False

    @property
    def full_access(self):
        return self.role in (MANAGER, OPS)

    @property
    def role_label(self):
        return ROLE_LABELS.get(self.role, self.role)

    @property
    def initials(self):
        parts = self.name.split()
        return (parts[0][:1] + (parts[1][:1] if len(parts) > 1 else parts[0][1:2])).upper()


class Lead(TimestampMixin, db.Model):
    __tablename__ = "leads"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    phone = db.Column(db.String(10), nullable=False, unique=True)  # normalised, the duplicate key
    email = db.Column(db.String(200))
    yoa = db.Column(db.String(40))
    stage = db.Column(db.String(20), nullable=False, default=UNTOUCHED)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner = db.relationship("User", lazy="joined", foreign_keys=[owner_id])
    assigned_at = db.Column(db.DateTime(timezone=True))
    next_action_at = db.Column(db.DateTime(timezone=True))
    reminder_on = db.Column(db.Boolean, nullable=False, default=False)  # "Add to my Google Calendar"
    cal_uid = db.Column(db.String(80))  # calendar event id, stable per lead
    cal_seq = db.Column(db.Integer, nullable=False, default=0)
    cal_owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))  # whose calendar has the event now
    cal_at = db.Column(db.DateTime(timezone=True))  # event time currently in that calendar
    attempts = db.Column(db.Integer, nullable=False, default=0)
    enquiry_count = db.Column(db.Integer, nullable=False, default=1)
    first_enquiry_at = db.Column(db.DateTime(timezone=True))
    last_enquiry_at = db.Column(db.DateTime(timezone=True))
    sources = db.Column(JSONB, nullable=False, default=list)  # distinct source names
    last_remark = db.Column(db.Text)
    tags = db.Column(JSONB, nullable=False, default=list)  # objection tags from AI fill
    repeat_unseen = db.Column(db.Boolean, nullable=False, default=False)
    reopened_at = db.Column(db.DateTime(timezone=True))
    closing_email_sent_at = db.Column(db.DateTime(timezone=True))
    is_demo = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc)

    __table_args__ = (
        Index("ix_leads_owner_stage", "owner_id", "stage"),
        Index("ix_leads_next_action", "next_action_at"),
        Index("ix_leads_assigned_at", "assigned_at"),
        Index("ix_leads_last_enquiry", "last_enquiry_at"),
    )


class Enquiry(TimestampMixin, db.Model):
    """One row from the sheet that pointed at a lead (a lead can have many)."""
    __tablename__ = "enquiries"
    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    source = db.Column(db.String(60), nullable=False)
    enquiry_at = db.Column(db.DateTime(timezone=True))
    sync_run_id = db.Column(db.Integer, db.ForeignKey("sync_runs.id"))


class Activity(TimestampMixin, db.Model):
    """Permanent timeline. Never updated, never deleted with the UI."""
    __tablename__ = "activities"
    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    user = db.relationship("User", lazy="joined")
    kind = db.Column(db.String(24), nullable=False)  # created, stage, remark, assign, reopen, repeat, reminder, email, edit
    message = db.Column(db.Text, nullable=False)
    data = db.Column(JSONB)

    __table_args__ = (Index("ix_activities_lead_created", "lead_id", "created_at"),)


class SheetRow(db.Model):
    """Fingerprints of sheet rows already processed — a row is handled once, ever."""
    __tablename__ = "sheet_rows"
    fingerprint = db.Column(db.String(64), primary_key=True)
    tab = db.Column(db.String(120), nullable=False)
    lead_id = db.Column(db.Integer, db.ForeignKey("leads.id", ondelete="SET NULL"))
    seen_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now_utc)


class SyncRun(db.Model):
    __tablename__ = "sync_runs"
    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now_utc)
    finished_at = db.Column(db.DateTime(timezone=True))
    trigger = db.Column(db.String(16), nullable=False)  # schedule | manual
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    user = db.relationship("User")
    status = db.Column(db.String(16), nullable=False, default="running")  # running|ok|error
    stats = db.Column(JSONB, nullable=False, default=dict)
    error = db.Column(db.Text)


class ImportIssue(TimestampMixin, db.Model):
    __tablename__ = "import_issues"
    id = db.Column(db.Integer, primary_key=True)
    sync_run_id = db.Column(db.Integer, db.ForeignKey("sync_runs.id", ondelete="CASCADE"), index=True)
    tab = db.Column(db.String(120))
    row_number = db.Column(db.Integer)
    raw_name = db.Column(db.String(200))
    raw_phone = db.Column(db.String(80))
    reason = db.Column(db.String(200), nullable=False)


class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(JSONB)


class EmailLog(TimestampMixin, db.Model):
    __tablename__ = "email_log"
    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("leads.id", ondelete="SET NULL"), index=True)
    to = db.Column(db.String(200), nullable=False)
    subject = db.Column(db.String(300), nullable=False)
    kind = db.Column(db.String(24), nullable=False)  # calendar | repeat | closing
    status = db.Column(db.String(12), nullable=False)  # sent | failed | skipped
    error = db.Column(db.Text)


class AiSummary(TimestampMixin, db.Model):
    __tablename__ = "ai_summaries"
    id = db.Column(db.Integer, primary_key=True)
    date_from = db.Column(db.Date, nullable=False)
    date_to = db.Column(db.Date, nullable=False)
    trigger = db.Column(db.String(16), nullable=False, default="manual")
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    remark_count = db.Column(db.Integer, nullable=False, default=0)
    content = db.Column(JSONB, nullable=False)


# ---- settings helpers --------------------------------------------------------
DEFAULT_SETTINGS = {
    # source name -> tab reference: a numeric gid (preferred) or a tab name
    "source_tabs": {SOURCE_MARKETING: "0", SOURCE_LANDING: "954242281"},
    "date_order": "DMY",
    "closing_email_enabled": False,
    "closing_email_subject": "Welcome to DBMCI, {name}",
    "closing_email_body": (
        "Dear {name},\n\nThank you for choosing DBMCI. Your enrolment is confirmed and our team "
        "will share the next steps with you shortly.\n\nWarm regards,\nTeam DBMCI"
    ),
    "demo_mask": False,
    "rr_last_user_id": None,
}


def get_setting(key):
    row = db.session.get(Setting, key)
    if row is None:
        return DEFAULT_SETTINGS.get(key)
    return row.value


def set_setting(key, value):
    row = db.session.get(Setting, key)
    if row is None:
        db.session.add(Setting(key=key, value=value))
    else:
        row.value = value


def log_activity(lead, kind, message, user=None, data=None):
    act = Activity(lead_id=lead.id, user_id=user.id if user else None, kind=kind, message=message, data=data)
    db.session.add(act)
    return act


def count_query(q):
    return db.session.execute(q.with_only_columns(func.count(), maintain_column_froms=True).order_by(None)).scalar_one()
