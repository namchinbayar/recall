"""Freshness: how long ago a memory was last known to be true.

A memory is true on the day it is stored. After that nothing says so again unless someone does:
`verify` stamps `verified_at` on it, and saving the very same fact again counts as saying so
(agent/memory.py). A memory nobody confirmed for longer than its category allows is *stale*:
search and the lists label it, so an assistant treats it as a lead to check, and `waiting` lists
those to go through, longest unconfirmed first. Stale is a label only: nothing is hidden or retired.

How long a fact stays good depends on what it is about. Tools, machines and projects change in
months; who someone is hardly changes. RECALL_STALE_DAYS sets one number of days for every
category instead; 0 turns the labels off.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from . import categories, db, rooms
from .config import Settings

# Days a memory stays good without being confirmed, by category. None: never goes stale.
DAYS: dict[str, int | None] = {
    "identity": None,
    "preferences": 365,
    "stack": 180,
    "projects": 120,
    "people": 365,
    "devices": 180,
    "health": 365,
    "money": 365,
    "places": 365,
    "routines": 180,
    categories.NONE: 365,
}


def days_for(tags: list[str] | None) -> int | None:
    """How many days a memory with these tags stays good; None when it never goes stale."""
    override = os.environ.get("RECALL_STALE_DAYS", "").strip()
    if override:
        try:
            return int(override) if int(override) > 0 else None
        except ValueError:
            pass
    return DAYS.get(categories.of(tags or []) or categories.NONE, DAYS[categories.NONE])


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def checked(created_at: datetime | None, verified_at: datetime | None) -> datetime | None:
    """When a memory was last known to be true: when it was confirmed, else when it was stored."""
    at = verified_at or created_at
    return _utc(at) if at else None


def stale(tags: list[str] | None, created_at: datetime | None, verified_at: datetime | None = None,
          now: datetime | None = None) -> bool:
    """Whether a memory went unconfirmed for longer than its category allows. Only memories:
    a saved page or a note says what it said on its date, and that does not go out of date."""
    tags = tags or []
    if "memory" not in tags or "vault" in tags:
        return False
    limit, at = days_for(tags), checked(created_at, verified_at)
    if limit is None or at is None:
        return False
    return (now or datetime.now(timezone.utc)) - at > timedelta(days=limit)


def label(tags: list[str] | None, created_at: datetime | None, verified_at: datetime | None = None,
          now: datetime | None = None) -> str:
    """What to show beside a stale memory, or nothing for a fresh one."""
    if not stale(tags, created_at, verified_at, now):
        return ""
    at = checked(created_at, verified_at)
    return f"stale: last confirmed {at:%Y-%m-%d}, check before relying on it"


def verify(settings: Settings, source: str, now: datetime | None = None) -> datetime:
    """Say a stored memory is still true: it and its identical copies count as confirmed now."""
    from .agent import memory

    if not memory.MEMORY_ID.match(source or ""):
        raise ValueError("only a memory can be confirmed: memory:xxxxxxxxxxxx")
    coll = db.chunks(settings)
    if coll.find_one({"source": source}, {"_id": 1}) is None:
        raise ValueError(f"{source} is not a stored memory (it may be retired or forgotten)")
    now = now or datetime.now(timezone.utc)
    for one in (source, *memory.duplicates(settings, source)):
        coll.update_many({"source": one}, {"$set": {"verified_at": now}})
    return now


FIELDS = {"_id": 0, "source": 1, "text": 1, "tags": 1, "created_at": 1, "verified_at": 1,
          "replaces": 1, "learned.replaces": 1}


def waiting(settings: Settings, limit: int = 20, now: datetime | None = None) -> list[dict]:
    """The owner's stale memories, the longest unconfirmed first. `limit` 0 lists them all."""
    from .agent import memory

    now = now or datetime.now(timezone.utc)
    rows = db.chunks(settings).find({"tags": {"$all": [memory.MEMORY_TAG], "$nin": [rooms.TAG, "vault"]}}, FIELDS)
    found = [r for r in rows if memory.MEMORY_ID.fullmatch(r["source"])
             and stale(r.get("tags"), r.get("created_at"), r.get("verified_at"), now)]
    found.sort(key=lambda r: checked(r.get("created_at"), r.get("verified_at")))
    return found[:limit] if limit else found
