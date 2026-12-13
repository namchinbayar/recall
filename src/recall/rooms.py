"""Rooms: pools of memories kept apart from the owner's own, which several assistants share.

A room's memories are ordinary memory chunks with two more tags: `room` and `room:<name>`.
Search leaves every chunk tagged `room` out unless it is asked for one room (search.py), so
room memories never mix into the owner's results, lists, profile or learning. The `rooms`
collection says which rooms exist, so a typo makes an error instead of a new room.

Who may use a room: the owner's own sign-in, and any assistant on this machine, uses every room by
naming it. An agent key can be limited to rooms (RECALL_AGENT_KEYS name:<hex>:rooms=a+b, see
online.py); such a key reaches only search, remember and list_memories, and only inside them.

Sharing between accounts (accounts.py): a room lives in the database of the account that made it
(its host). The host makes an invite code (invite); the code is single use, lasts INVITE_DAYS, and
only its SHA-256 is stored, in the owner's database (the registry every account can reach). The
account that joins with it gets a link in its own `rooms` collection under a name of its choosing
(join), and the host's room lists it as a member. Every call that names a linked room runs on the
host's database, inside that room alone (place), after checking the host still lists the caller:
a member the host removes (remove_member) or who leaves (leave) loses the room at once. A room
someone joined cannot be passed on: only its host invites.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from . import db
from .config import Settings

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TAG = "room"
MAX_PURPOSE = 300
INVITE_PREFIX = "rinv_"
INVITE_DAYS = 7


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


def _at(settings: Settings, database: str) -> Settings:
    """The same cluster and keys, on another account's database (and nothing else besides)."""
    return dataclasses.replace(settings, db_name=database, read_dbs=())


def place(settings: Settings, name: str) -> tuple[Settings, str]:
    """Where a room named by this account lives: (settings for that database, the room's name
    there). A room of its own is here; a room it joined is on its host, if the host still has it
    as a member. ValueError for a bad, unknown or lost room."""
    name = check_name(name)
    row = db.rooms(settings).find_one({"name": name}, {"_id": 0, "link": 1})
    if row is None:
        raise ValueError(f"there is no room '{name}'; the owner makes one with create_room or `recall rooms --create {name}`")
    link = row.get("link")
    if not link:
        return settings, name
    host = _at(settings, link["database"])
    if not db.rooms(host).find_one({"name": link["room"], "members.database": settings.db_name}, {"_id": 1}):
        raise ValueError(f"room '{name}' is no longer shared with you; leave_room takes it off your list")
    return host, link["room"]


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


def invite(settings: Settings, registry: Settings, name: str, by: str | None = None,
           now: datetime | None = None) -> tuple[str, datetime]:
    """A single-use code another account joins this room with. Returns it and when it expires.
    Only the room's host can invite: a room this account joined is refused."""
    name = check_name(name)
    row = db.rooms(settings).find_one({"name": name}, {"_id": 0, "link": 1})
    if row is None:
        raise ValueError(f"there is no room '{name}'")
    if row.get("link"):
        raise ValueError(f"room '{name}' was shared with you; only the account that made it can invite")
    now = now or datetime.now(timezone.utc)
    code = INVITE_PREFIX + secrets.token_urlsafe(18)
    expires = now + timedelta(days=INVITE_DAYS)
    db.room_invites(registry).insert_one({"hash": _hash(code), "database": settings.db_name, "room": name,
                                          "by": by, "created_at": now, "expires_at": expires, "used_by": None})
    return code, expires


def join(settings: Settings, registry: Settings, code: str, as_name: str | None = None,
         now: datetime | None = None) -> str:
    """Join a room with an invite code; returns the name this account knows it by. The code is
    spent even when the name is taken, so check names first (as_name picks another)."""
    code = (code or "").strip()
    if not code.startswith(INVITE_PREFIX):
        raise ValueError(f"an invite code starts with {INVITE_PREFIX}")
    now = now or datetime.now(timezone.utc)
    found = db.room_invites(registry).find_one({"hash": _hash(code)})
    if found is None or found.get("used_by") or _aware(found["expires_at"]) <= now:
        raise ValueError("that invite code is unknown, used or expired; ask for a new one")
    if found["database"] == settings.db_name:
        raise ValueError("that room is already yours")
    local = check_name(as_name or found["room"])
    if db.rooms(settings).find_one({"name": local}, {"_id": 1}):
        raise ValueError(f"you already have a room '{local}'; join with another name (as_name)")
    spent = db.room_invites(registry).update_one({"hash": _hash(code), "used_by": None},
                                                 {"$set": {"used_by": settings.db_name, "used_at": now}})
    if spent.modified_count != 1:
        raise ValueError("that invite code was just used")
    host = _at(settings, found["database"])
    room = db.rooms(host).find_one({"name": found["room"]}, {"_id": 0, "purpose": 1})
    if room is None:
        raise ValueError("that room no longer exists")
    db.rooms(host).update_one({"name": found["room"]},
                              {"$push": {"members": {"database": settings.db_name, "joined_at": now}}})
    db.rooms(settings).insert_one({"name": local, "purpose": room.get("purpose"), "created_at": now,
                                   "link": {"database": found["database"], "room": found["room"]}})
    return local


def leave(settings: Settings, name: str) -> bool:
    """Leave a room this account joined. False when it has no such joined room."""
    name = check_name(name)
    row = db.rooms(settings).find_one({"name": name}, {"_id": 0, "link": 1})
    if not row or not row.get("link"):
        return False
    db.rooms(_at(settings, row["link"]["database"])).update_one(
        {"name": row["link"]["room"]}, {"$pull": {"members": {"database": settings.db_name}}})
    db.rooms(settings).delete_one({"name": name})
    return True


def members(settings: Settings, registry: Settings, name: str) -> list[dict]:
    """Who else uses one of this account's rooms: [{database, who, joined_at}]. `who` is the
    account's user id and note from the registry, or "owner"."""
    name = check_name(name)
    row = db.rooms(settings).find_one({"name": name}, {"_id": 0, "members": 1, "link": 1})
    if row is None:
        raise ValueError(f"there is no room '{name}'")
    if row.get("link"):
        raise ValueError(f"room '{name}' was shared with you; its members are the host's to see")
    names = {a["database"]: a for a in db.accounts(registry).find({}, {"_id": 0, "subject": 1, "database": 1, "note": 1})}
    out = []
    for m in row.get("members") or []:
        a = names.get(m["database"])
        who = "owner" if m["database"] == registry.db_name else (
            f"{a['subject']}" + (f" ({a['note']})" if a.get("note") else "") if a else m["database"])
        out.append({"database": m["database"], "who": who, "joined_at": m.get("joined_at")})
    return out


def remove_member(settings: Settings, registry: Settings, name: str, member: str) -> bool:
    """Take an account out of one of this account's rooms, by its user id, its database, or
    "owner". It loses the room on its next call. False when it was not a member."""
    name = check_name(name)
    member = (member or "").strip()
    database = registry.db_name if member == "owner" else member
    if member != "owner" and not database.startswith("recall_u_"):
        found = db.accounts(registry).find_one({"subject": member}, {"_id": 0, "database": 1})
        database = found["database"] if found else member
    row = db.rooms(settings).find_one({"name": name}, {"_id": 0, "link": 1})
    if row is None:
        raise ValueError(f"there is no room '{name}'")
    if row.get("link"):
        raise ValueError(f"room '{name}' was shared with you; only its host removes members")
    done = db.rooms(settings).update_one({"name": name}, {"$pull": {"members": {"database": database}}})
    return done.modified_count == 1


def forget_account(registry: Settings, database: str, others: list[str]) -> None:
    """An account is gone (accounts.remove): take it out of every room it had joined, and drop
    every link to its rooms, in the owner's database and each of `others`."""
    for name in [registry.db_name, *others]:
        here = _at(registry, name)
        db.rooms(here).update_many({"members.database": database}, {"$pull": {"members": {"database": database}}})
        db.rooms(here).delete_many({"link.database": database})
    db.room_invites(registry).delete_many({"database": database})


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def listing(settings: Settings) -> list[dict]:
    """Every room with its purpose and how many memories it holds, by name. A room this account
    joined says whose it is (`shared`: True) and counts what its host holds; one it shares says
    how many others use it (`members`)."""
    out = []
    for r in db.rooms(settings).find({}, {"_id": 0, "name": 1, "purpose": 1, "created_at": 1, "link": 1, "members": 1}).sort("name", 1):
        link, others = r.pop("link", None), r.pop("members", None) or []
        where, room = (_at(settings, link["database"]), link["room"]) if link else (settings, r["name"])
        r["memories"] = db.chunks(where).count_documents({"tags": tag(room)})
        r["shared"] = bool(link)
        r["members"] = len(others)
        out.append(r)
    return out
