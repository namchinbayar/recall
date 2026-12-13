"""Accounts: other people (or a second sign-in of the owner's) with a recall of their own.

The owner is whoever RECALL_ONLINE_SUBJECTS lists, and uses the configured database as always.
A member is a sign-in the owner added with `recall accounts --add <user id>`: it gets its own
database on the same cluster, `recall_u_<12 hex of SHA-256(user id)>`, with the same collections
and indexes, and every request it makes reads and writes only that database (mcp_server._settings
returns the member's settings for the length of the request). Nothing a member does reaches the
owner's data, and the owner's tools see none of the member's.

A member gets the memory tools and the app's memory routes (online.MEMBER_TOOLS, api.MEMBER_ROUTES);
everything that reads the owner's machine or life (events, metrics, sessions, open items, the
profile, the vault, /serve) stays the owner's.

The registry is the `accounts` collection in the owner's database. A member can be held to a
number of calls a day (RECALL_MEMBER_DAILY_CALLS, 0 = no limit, the default); the count is kept in
`usage`, one document per member and day.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone

from pymongo import ReturnDocument

from . import db
from .config import Settings

PREFIX = "recall_u_"
DAILY_CALLS = int(os.environ.get("RECALL_MEMBER_DAILY_CALLS", "0") or 0)
MAX_NOTE = 200


@dataclass(frozen=True)
class Account:
    subject: str
    database: str
    note: str | None = None


def database_for(subject: str) -> str:
    return PREFIX + hashlib.sha256(subject.encode()).hexdigest()[:12]


def settings_for(owner: Settings, account: Account) -> Settings:
    """The owner's settings pointed at the member's database. The owner's read-only databases
    (RECALL_READ_DBS) are dropped: a member searches nothing but their own."""
    return dataclasses.replace(owner, db_name=account.database, read_dbs=())


def find(owner: Settings, subject: str) -> Account | None:
    row = db.accounts(owner).find_one({"subject": subject}, {"_id": 0, "subject": 1, "database": 1, "note": 1})
    return Account(row["subject"], row["database"], row.get("note")) if row else None


def add(owner: Settings, subject: str, note: str | None = None) -> tuple[Account, str]:
    """Register a member and set up their database's indexes. Returns the account and what
    `recall init` would say about the indexes. Adding one already there only checks its indexes."""
    subject = (subject or "").strip()
    if not subject:
        raise ValueError("give the user id the sign-in shows (the server logs it when it refuses one)")
    if subject == owner.db_name or database_for(subject) == owner.db_name:
        raise ValueError("that would be the owner's own database")
    account = find(owner, subject) or Account(subject, database_for(subject), (note or "").strip()[:MAX_NOTE] or None)
    db.accounts(owner).update_one(
        {"subject": subject},
        {"$setOnInsert": {"subject": subject, "database": account.database, "note": account.note,
                          "created_at": datetime.now(timezone.utc)}},
        upsert=True)
    return account, db.ensure_indexes(settings_for(owner, account))


def remove(owner: Settings, subject: str) -> Account | None:
    """Take a member out and drop their database, everything in it. Returns who was removed."""
    account = find(owner, subject)
    if account is None:
        return None
    if not account.database.startswith(PREFIX):        # never drop anything that is not a member's
        raise ValueError(f"refusing to drop {account.database}: not a member's database")
    from . import rooms

    db.client(owner).drop_database(account.database)
    others = [a["database"] for a in listing(owner) if a.get("database") != account.database]
    rooms.forget_account(owner, account.database, others)
    db.accounts(owner).delete_many({"subject": subject})
    db.usage(owner).delete_many({"subject": subject})
    return account


def listing(owner: Settings) -> list[dict]:
    return list(db.accounts(owner).find({}, {"_id": 0}).sort("created_at", 1))


def count_call(owner: Settings, subject: str, now: datetime | None = None) -> bool:
    """Count one call against today's limit. False when the member is over it (nothing is
    counted then); always True when there is no limit."""
    if DAILY_CALLS <= 0:
        return True
    day = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    row = db.usage(owner).find_one_and_update(
        {"subject": subject, "day": day}, {"$inc": {"calls": 1}}, upsert=True,
        return_document=ReturnDocument.AFTER)
    if row["calls"] > DAILY_CALLS:
        db.usage(owner).update_one({"subject": subject, "day": day}, {"$inc": {"calls": -1}})
        return False
    return True
