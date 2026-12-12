"""Rooms: pools of memories kept apart from the owner's own, which several assistants share.

A room's memories are ordinary memory chunks with two more tags: `room` and `room:<name>`.
Search leaves every chunk tagged `room` out unless it is asked for one room (search.py), so
room memories never mix into the owner's results, lists, profile or learning. The `rooms`
collection says which rooms exist, so a typo makes an error instead of a new room.

Who may use a room: the owner's own sign-in, and any assistant on this machine, uses every room by
naming it. An agent key can be limited to rooms (RECALL_AGENT_KEYS name:<hex>:rooms=a+b, see
online.py); such a key reaches only search, remember and list_memories, and only inside them.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from . import db
from .config import Settings

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TAG = "room"
MAX_PURPOSE = 300


def tag(name: str) -> str:
    return f"{TAG}:{name}"


def room_of(tags: list[str] | None) -> str | None:
    """The room a chunk belongs to, from its tags; None for the owner's own."""
    return next((t.split(":", 1)[1] for t in tags or () if t.startswith(f"{TAG}:")), None)


def check_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not NAME.match(name):
        raise ValueError("a room's name is 1 to 32 lowercase letters, digits or dashes, e.g. claude")
    return name


def create(settings: Settings, name: str, purpose: str | None = None, by: str | None = None) -> bool:
    """Make a room. Returns False when it already exists (nothing changes then)."""
    name = check_name(name)
    if db.rooms(settings).find_one({"name": name}, {"_id": 1}):
        return False
    db.rooms(settings).insert_one({"name": name, "purpose": (purpose or "").strip()[:MAX_PURPOSE] or None,
                                   "created_by": by, "created_at": datetime.now(timezone.utc)})
    return True


def require(settings: Settings, name: str) -> str:
    """The room's name, checked and known; ValueError for a bad or unknown one."""
    name = check_name(name)
    if not db.rooms(settings).find_one({"name": name}, {"_id": 1}):
        raise ValueError(f"there is no room '{name}'; the owner makes one with create_room or `recall rooms --create {name}`")
    return name


def listing(settings: Settings) -> list[dict]:
    """Every room with its purpose and how many memories it holds, by name."""
    out = []
    for r in db.rooms(settings).find({}, {"_id": 0, "name": 1, "purpose": 1, "created_at": 1}).sort("name", 1):
        r["memories"] = db.chunks(settings).count_documents({"tags": tag(r["name"])})
        out.append(r)
    return out
