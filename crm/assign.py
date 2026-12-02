"""Round robin: Naveen -> Siva -> Sathish -> ... across active, in-rotation users.

The pointer (last user assigned) is stored in settings so the rotation carries
on across syncs and days.
"""
from sqlalchemy import select

from .extensions import db
from .models import User, get_setting, set_setting


class RoundRobin:
    def __init__(self):
        self.users = db.session.execute(
            select(User).where(User.active.is_(True), User.in_rotation.is_(True))
            .order_by(User.rotation_order, User.id)
        ).scalars().all()
        last = get_setting("rr_last_user_id")
        ids = [u.id for u in self.users]
        self.pos = ids.index(last) if last in ids else -1

    def next(self):
        if not self.users:
            return None
        self.pos = (self.pos + 1) % len(self.users)
        return self.users[self.pos]

    def save(self):
        if self.users and self.pos >= 0:
            set_setting("rr_last_user_id", self.users[self.pos].id)
