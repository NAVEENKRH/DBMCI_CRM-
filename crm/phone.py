import re

_MOBILE = re.compile(r"^[6-9]\d{9}$")


def normalize_phone(raw):
    """Return a 10-digit Indian mobile number, or None if it isn't one.

    Accepts +91, 91, 0 prefixes, spaces, dashes, brackets and numbers that
    Sheets exported as floats (9845012873.0).
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".")[0]
    digits = re.sub(r"\D", "", s)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) == 13 and digits.startswith("091"):
        digits = digits[3:]
    return digits if _MOBILE.match(digits) else None


def display_phone(digits, masked=False):
    """98450 12873, or 98XXX XX873 when demo masking is on."""
    if not digits:
        return ""
    if len(digits) != 10:
        return digits
    if masked:
        return f"{digits[:2]}XXX XX{digits[7:]}"
    return f"{digits[:5]} {digits[5:]}"


def mask_email(email):
    if not email or "@" not in email:
        return email or ""
    user, domain = email.split("@", 1)
    return f"{user[:1]}•••@{domain}"
