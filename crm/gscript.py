"""Talk to the team's Google Apps Script web app (see google_apps_script.gs).

The script runs inside a Google account, so it can create real Google Calendar
events and send Gmail without SMTP passwords, app passwords or Google Cloud setup.
"""
import logging

import requests
from flask import current_app

log = logging.getLogger(__name__)


class ScriptError(Exception):
    pass


def configured():
    c = current_app.config
    return bool(c.get("GOOGLE_SCRIPT_URL") and c.get("GOOGLE_SCRIPT_SECRET"))


def call(action, **payload):
    c = current_app.config
    body = {"action": action, "secret": c["GOOGLE_SCRIPT_SECRET"], **payload}
    try:
        r = requests.post(c["GOOGLE_SCRIPT_URL"], json=body, timeout=30, allow_redirects=True)
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        raise ScriptError(f"Google script unreachable or gave an odd answer: {e}") from e
    if not data.get("ok"):
        raise ScriptError(f"Google script said: {data.get('error', 'unknown error')}")
    return data
