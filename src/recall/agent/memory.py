"""Agent memory: durable facts stored as chunks so search finds them."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from .. import db, embed, rooms
from ..config import Settings

MEMORY_TAG = "memory"
MEMORY_ID = re.compile(r"^memory:[0-9a-f]{12}$")
REPLACED = "replaced by a newer fact"     # the same words `recall learn` writes when it retires one


def remember(
    settings: Settings, fact: str, tags: list[str] | None = None, *,
    vector: list[float] | None = None, created_at: datetime | None = None, extra: dict | None = None,
    replaces: str | None = None, room: str | None = None, category: str | None = None,
) -> str:
    """Store one fact as a single chunk. Returns the source id. A fact that looks like it
    holds a secret is refused (ValueError), as sync refuses such a file.
    `vector` saves a second embedding when the caller already has one; `created_at` is
    when the fact was said, for facts learned later; `extra` adds fields to the chunk.

    `replaces` names a stored memory this fact corrects: the new fact is stored first, then the
    old one is retired (not deleted), so `restore` can bring it back. The retirement names the
    new fact as what replaced it, as `recall learn` does. Stored memories with the very same
    words in the same project and place (`duplicates`) are retired with it, so the corrected
    text does not stay searchable under another id. An id that is not a stored memory is
    refused before anything is written.

    `room` stores the fact in that room (rooms.py) instead of the owner's own memory; a fact
    in a room can only replace one in the same room.

    `category` is one of categories.NAMES. A fact that replaces another keeps that one's category
    unless it names its own."""
    from .. import categories, sync

    fact = fact.strip()
    if not fact:
        raise ValueError("empty fact")
    sync.refuse_secret(fact)
    if any(t == rooms.TAG or t.startswith("room:") or t == "vault" for t in tags or []):
        raise ValueError("use room to choose a shared pool and the vault for secrets")
    if category:
        tags = categories.retag(tags, category)
    elif named := [t for t in tags or [] if t.startswith(categories.PREFIX)]:
        tags = categories.retag(tags, named[0][len(categories.PREFIX):])     # one, and one on the list
    if room is not None:
        room = rooms.require(settings, room)
        tags = [*(tags or []), rooms.TAG, rooms.tag(room)]
    if replaces is not None:
        replaces = replaces.strip()
        if not MEMORY_ID.match(replaces):
            raise ValueError("replaces takes a memory id, memory:xxxxxxxxxxxx; notes and saved pages cannot be replaced")
        old = db.chunks(settings).find_one({"source": replaces}, {"_id": 1, "tags": 1})
        if old is None:
            raise ValueError(f"{replaces} is not a stored memory (it may already be retired or forgotten)")
        if rooms.room_of(old.get("tags")) != room:
            raise ValueError(f"{replaces} is in {_place(rooms.room_of(old.get('tags')))}, "
                             f"and this fact goes to {_place(room)}: a memory can only replace one in the same place")
        prior = old.get("tags", [])
        if not room and all(t.startswith(("confidence:", "project:", categories.PREFIX)) for t in tags or []):
            topics = [t for t in prior if t not in (rooms.TAG, "learned", MEMORY_TAG)
                      and not t.startswith(("room:", "confidence:", "project:", categories.PREFIX))]
            tags = [*(tags or []), *topics]
        if not any(t.startswith("project:") for t in tags):
            tags = [*tags, *(t for t in prior if t.startswith("project:"))]
        if categories.of(tags) is None and (kept := categories.of(prior)):
            tags = categories.retag(tags, kept)
        extra = {**(extra or {}), "replaces": replaces}
    labels = sorted({MEMORY_TAG, *(tags or [])})
    copies = duplicates(settings, replaces) if replaces is not None else []
    if replaces is None and vector is None and not extra:
        # Reuse an identical manual save in the same scope before paying to embed it.
        existing = db.chunks(settings).find_one({"text": fact, "tags": labels}, {"source": 1})
        if existing and MEMORY_ID.fullmatch(existing["source"]):
            # Saying the same fact again says it is still true (freshness.py).
            db.chunks(settings).update_many({"source": existing["source"]},
                                            {"$set": {"verified_at": datetime.now(timezone.utc)}})
            return existing["source"]
    source = f"memory:{uuid.uuid4().hex[:12]}"
    if vector is None:
        vector = embed.embed_documents(settings, [fact])[0]
    db.chunks(settings).insert_one({
        "source": source,
        "title": fact[:72] + ("..." if len(fact) > 72 else ""),
        "chunk_index": 0,
        "text": fact,
        "embedding": vector,
        "tags": labels,
        "model": settings.doc_model,
        "created_at": created_at or datetime.now(timezone.utc),
        **(extra or {}),
    })
    if replaces is not None:
        for old_id in (replaces, *copies):
            retire(settings, old_id, REPLACED, by=source)
    return source


def duplicates(settings: Settings, source: str) -> list[str]:
    """Other stored memories that say the same as `source`, word for word, in the same project
    and the same place (the owner's memory or one room). These are the records `review` shows
    as one card."""
    coll = db.chunks(settings)
    one = coll.find_one({"source": source}, {"_id": 0, "text": 1, "tags": 1})
    if one is None:
        return []

    def scope(tags):
        tags = tags or []
        return rooms.room_of(tags), "vault" in tags, sorted(t for t in tags if t.startswith("project:"))

    rows = coll.find({"text": one["text"], "tags": MEMORY_TAG}, {"_id": 0, "source": 1, "tags": 1})
    return sorted({r["source"] for r in rows if r["source"] != source and MEMORY_ID.fullmatch(r["source"])
                   and scope(r.get("tags")) == scope(one.get("tags"))})


def _place(room: str | None) -> str:
    return f"room '{room}'" if room else "the owner's own memory"


def forget(settings: Settings, source: str) -> int:
    if not source.startswith("memory:"):
        raise ValueError("forget only removes memory:* sources; use `recall rm` for others")
    # Identical copies show as one memory everywhere, so forgetting it removes them all.
    gone = [source, *duplicates(settings, source)]
    return db.chunks(settings).delete_many({"source": {"$in": gone}}).deleted_count


def recent(settings: Settings, limit: int = 20, tag: str | None = None, room: str | None = None,
           category: str | None = None) -> list[dict]:
    """The newest memories: the owner's own, or with `room`, that room's; with `tag` or `category`,
    only those that also carry it."""
    from .. import categories

    also = [*([tag] if tag else []), *([categories.tag(category)] if category else [])]
    if room:
        match = {"tags": {"$all": [MEMORY_TAG, rooms.tag(room), *also]}}
    else:
        match = {"tags": {"$all": [MEMORY_TAG, *also], "$nin": [rooms.TAG, "vault"]}}
    cur = (
        db.chunks(settings)
        .find(match, {"_id": 0, "source": 1, "text": 1, "tags": 1, "created_at": 1, "verified_at": 1,
                      "replaces": 1, "learned.replaces": 1})
        .sort("created_at", -1)
        .limit(limit)
    )
    return list(cur)


_ONE = {"_id": 0, "source": 1, "text": 1, "tags": 1, "created_at": 1, "verified_at": 1, "replaces": 1, "learned.replaces": 1, "retired": 1}


def get(settings: Settings, source: str) -> dict | None:
    """One memory by id, stored or retired (a retired one carries its `retired` stamp)."""
    if not MEMORY_ID.match(source):
        return None
    return db.chunks(settings).find_one({"source": source}, _ONE) or db.retired(settings).find_one({"source": source}, _ONE)


def replaced(row: dict) -> str | None:
    """The memory a stored one replaced, whether an assistant said so or `recall learn` did."""
    return row.get("replaces") or (row.get("learned") or {}).get("replaces") or None


def retire(settings: Settings, source: str, why: str, by: str | None = None, session: str | None = None) -> int:
    """Take a memory out of every search without losing it: its chunk moves to the
    `retired` collection with a note of why. Returns how many chunks moved."""
    if not source.startswith("memory:"):
        raise ValueError("only memory:* sources can be retired")
    docs = list(db.chunks(settings).find({"source": source}))
    if not docs:
        return 0
    stamp = {"at": datetime.now(timezone.utc), "why": why[:300], "by": by, "session": session}
    db.retired(settings).delete_many({"source": source})
    db.retired(settings).insert_many([{**d, "retired": stamp} for d in docs])
    db.chunks(settings).delete_many({"source": source})
    return len(docs)


def restore(settings: Settings, source: str) -> int:
    """Put a retired memory back where search finds it."""
    docs = list(db.retired(settings).find({"source": source}))
    if not docs:
        return 0
    for d in docs:
        d.pop("retired", None)
    db.chunks(settings).delete_many({"source": source})
    db.chunks(settings).insert_many(docs)
    db.retired(settings).delete_many({"source": source})
    return len(docs)


def retired(settings: Settings, limit: int = 20) -> list[dict]:
    cur = (
        db.retired(settings)
        .find({}, {"_id": 0, "source": 1, "text": 1, "tags": 1, "created_at": 1, "retired": 1})
        .sort("retired.at", -1)
        .limit(limit)
    )
    return list(cur)


def confidence(tags: list[str]) -> str:
    if "confidence:confirmed" in tags:
        return "confirmed"
    if "learned" in tags or "confidence:inferred" in tags:
        return "inferred"
    return "unverified"


# Only compare facts that name the same subject and property. A match is a
# suggestion to review both sources, never permission to change either one.
_PROPERTY = re.compile(r"^(.{2,90}?)\s+(is|are|uses|prefers|runs|lives in|works at)\s+(.+)$", re.I)


def review(rows: list[dict]) -> list[dict]:
    """Group repeats at read time. Keep individual ids available for corrections."""
    from .. import freshness

    groups, properties = {}, {}
    for row in rows:
        tags = row.get("tags") or []
        if not MEMORY_ID.fullmatch(row["source"]) or {"room", "vault"}.intersection(tags):
            continue
        project = next((t[8:] for t in tags if t.startswith("project:")), "")
        text = row["text"].strip()
        key = (project, text)
        if key in groups:
            groups[key]["copies"].append(row["source"])
            continue
        card = {"id": row["source"], "text": text, "project": project,
                "date": row["created_at"].date().isoformat(), "confidence": confidence(tags),
                "category": next((t[9:] for t in tags if t.startswith("category:")), None),
                "stale": freshness.stale(tags, row.get("created_at"), row.get("verified_at")),
                "copies": [], "review": []}
        groups[key] = card
        if match := _PROPERTY.match(" ".join(text.split()).rstrip(".")):
            subject, verb, value = match.groups()
            prop = project, subject.casefold(), verb.lower()
            for other, old in properties.setdefault(prop, []):
                if value != old:
                    card["review"].append(other["id"])
                    other["review"].append(card["id"])
            properties[prop].append((card, value))
    return list(groups.values())
