"""Read the public Google Sheet. The CRM only ever reads it."""
import csv
import io
import re
from dataclasses import dataclass
from datetime import datetime

import requests
from dateutil import parser as dateparser

from .timeutil import IST

HEADERS = {"date": "date", "name": "name", "mail id": "email", "mailid": "email", "email": "email",
           "number": "phone", "phone": "phone", "mobile": "phone", "yoa": "yoa"}
REQUIRED = {"name", "phone"}


class SheetError(Exception):
    pass


def tab_url(sheet_id, tab_ref):
    tab_ref = str(tab_ref).strip()
    if tab_ref.isdigit():  # gid: exports cells exactly as shown, no type guessing
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={tab_ref}"
    return ("https://docs.google.com/spreadsheets/d/" + sheet_id
            + "/gviz/tq?tqx=out:csv&headers=1&sheet=" + requests.utils.quote(tab_ref))


def fetch_tab_csv(sheet_id, tab_ref, timeout=60):
    try:
        r = requests.get(tab_url(sheet_id, tab_ref), timeout=timeout)
    except requests.RequestException as e:
        raise SheetError(f"Could not reach Google Sheets for tab {tab_ref}: {e}") from e
    if r.status_code != 200 or "text/html" in r.headers.get("content-type", ""):
        raise SheetError(f"Tab {tab_ref}: Google returned HTTP {r.status_code}. "
                         "Is the sheet shared as 'Anyone with the link can view'?")
    r.encoding = "utf-8"
    return r.text


@dataclass
class SheetRecord:
    tab: str
    row_number: int  # as seen in Google Sheets (header = row 1)
    name: str
    raw_phone: str
    email: str
    yoa: str
    raw_date: str


def parse_csv(text, tab):
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return []
    cols = {}
    for i, h in enumerate(header):
        key = HEADERS.get(re.sub(r"\s+", " ", h.strip().lower()))
        if key and key not in cols:
            cols[key] = i
    missing = REQUIRED - cols.keys()
    if missing:
        raise SheetError(f"Tab {tab}: missing column(s) {', '.join(sorted(missing))}. Found: {header}")

    def cell(row, key):
        i = cols.get(key)
        return row[i].strip() if i is not None and i < len(row) else ""

    out = []
    for n, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        out.append(SheetRecord(tab=tab, row_number=n, name=cell(row, "name"), raw_phone=cell(row, "phone"),
                               email=cell(row, "email").lower(), yoa=cell(row, "yoa"), raw_date=cell(row, "date")))
    return out


def parse_sheet_date(raw, order="DMY"):
    """Parse the DATE cell as IST. Returns aware datetime or None. Never guesses day/month order."""
    raw = (raw or "").strip()
    if not raw:
        return None
    m = re.match(r"^Date\((\d+),(\d+),(\d+)(?:,(\d+),(\d+),(\d+))?\)$", raw)  # gviz style, month is 0-based
    if m:
        y, mo, d = int(m[1]), int(m[2]) + 1, int(m[3])
        hh, mm, ss = (int(m[4] or 0), int(m[5] or 0), int(m[6] or 0))
        return datetime(y, mo, d, hh, mm, ss, tzinfo=IST)
    try:
        if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", raw):
            dt = dateparser.isoparse(raw)
        else:
            dt = dateparser.parse(raw, dayfirst=(order == "DMY"), yearfirst=False)
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt
