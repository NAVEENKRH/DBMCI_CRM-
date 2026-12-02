from flask import g, request, url_for

from . import timeutil
from .gcal import google_link
from .models import (MANAGER, OPS, SOURCE_SHORT, STAGES, STAGES_NEEDING_REASON, STAGES_NEEDING_TIME,
                     get_setting)
from .phone import display_phone, mask_email

STAGE_CLASS = {s: "st-" + s.lower().replace(" ", "-") for s in STAGES}


def register_templating(app):
    def masked():
        if "demo_mask" not in g:
            try:
                g.demo_mask = bool(get_setting("demo_mask"))
            except Exception:  # noqa: BLE001
                g.demo_mask = False
        return g.demo_mask

    app.jinja_env.filters.update(
        phone=lambda p: display_phone(p, masked()),
        email=lambda e: mask_email(e) if masked() else (e or ""),
        when=timeutil.fmt_when,
        day=timeutil.fmt_date,
        stamp=timeutil.fmt_stamp,
        dtinput=timeutil.fmt_input,
        stage_class=lambda s: STAGE_CLASS.get(s, ""),
        src=lambda s: SOURCE_SHORT.get(s, s),
    )

    def url_with(**changes):
        """Current URL with some query args changed (None removes)."""
        args = request.args.to_dict(flat=False)
        for k, v in changes.items():
            if v is None:
                args.pop(k, None)
            else:
                args[k] = v if isinstance(v, list) else [v]
        args.pop("page", None) if "page" not in changes else None
        return url_for(request.endpoint, **(request.view_args or {}), **args)

    @app.context_processor
    def _ctx():
        return {
            "current_user": g.get("user"),
            "demo_mask": masked() if g.get("user") else False,
            "STAGES": STAGES,
            "STAGES_NEEDING_TIME": STAGES_NEEDING_TIME,
            "STAGES_NEEDING_REASON": STAGES_NEEDING_REASON,
            "url_with": url_with,
            "now_ist": timeutil.now_ist,
            "MANAGER": MANAGER,
            "gcal_link": google_link,
            "OPS": OPS,
        }
