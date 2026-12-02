import os

import pytest

# Tests drop and recreate every table: always use a separate test database, never DATABASE_URL.
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@/crm_test?host=/tmp")

from crm import create_app  # noqa: E402
from crm.extensions import db  # noqa: E402
from crm.models import AGENT, MANAGER, OPS, SOURCE_LANDING, SOURCE_MARKETING, User, set_setting  # noqa: E402


@pytest.fixture()
def app():
    app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False, "APP_BASE_URL": "https://crm.test",
                      "SQLALCHEMY_DATABASE_URI": TEST_DB.replace("postgresql://", "postgresql+psycopg://")})
    with app.app_context():
        db.drop_all()
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def team(app):
    users = {}
    for order, (name, email, role, rot) in enumerate([
        ("Manager", "naveen.kumar@dbmci.one", MANAGER, False),
        ("Naveen", "naveen.kumar@dbmi.edu.in", OPS, True),
        ("Siva", "siva.chowdary@dbmi.edu.in", AGENT, True),
        ("Sathish", "sathesh.kannan@dbmi.edu.in", AGENT, True),
    ]):
        u = User(name=name, email=email, role=role, in_rotation=rot, rotation_order=order, must_change_password=False)
        u.set_password("password-123")
        db.session.add(u)
        users[name] = u
    set_setting("source_tabs", {SOURCE_MARKETING: "111", SOURCE_LANDING: "222"})
    db.session.commit()
    return users


class FakeSheet:
    """Stand-in for Google Sheets: {tab_ref: [rows]} with header DATE,Name,MAIL ID,NUMBER,YOA."""

    def __init__(self):
        self.tabs = {"111": [], "222": []}

    def add(self, tab, date, name, phone, email="", yoa="2026"):
        self.tabs[tab].append([date, name, email, phone, yoa])

    def __call__(self, sheet_id, tab_ref):
        import csv
        import io
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["DATE", "Name", "MAIL ID", "NUMBER", "YOA"])
        w.writerows(self.tabs.get(str(tab_ref), []))
        return out.getvalue()


@pytest.fixture()
def sheet():
    return FakeSheet()


def login(client, email, pw="password-123"):
    return client.post("/login", data={"email": email, "password": pw})
