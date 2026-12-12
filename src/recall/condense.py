"""Notes that grew too long, and `recall condense`, which shortens one with the model.

A note kept by assistants (a Claude Code memory file, a saved note, a session note) only ever
grows: each session adds what it did and little is taken out. Past a point most of it is
superseded steps and repeats, and search answers from the stale parts as readily as from the
current ones. `recall doctor` warns about every note past RECALL_NOTE_MAX_KB (default 40;
0 turns the warning off), and `recall condense <source>` rewrites one with the model: every
lasting fact, decision and current state kept, history and repeats left out.

The original is never lost. Its chunks move whole to the `originals` collection, where no
search looks, and `recall condense --restore <source>` puts them back. Condensing a note a
second time keeps the first original, so a restore always brings back what was written.

What counts as a note: a source tagged memory-note (synced assistant memory files), a saved
note (note:...) and a session note (session:...). Saved pages, files added by hand and synced
configs are left alone: they are the thing itself, not a record about it.

A synced file keeps its sync hash, so `recall sync` leaves the condensed text in place until
the file itself changes; then the whole file is saved again, the doctor warns again, and the
stored original is replaced by the newer one on the next condense.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from . import chunk, db, ingest
from .config import Settings

NOTE_TAGS = ("memory-note",)
NOTE_PREFIXES = ("note:", "session:")
DEFAULT_MAX_KB = 40
MIN_TARGET = 4_000          # characters; below this a note is short enough as it is
SHRINK = 0.9                # an answer must be shorter than this share of the note to be kept
CONDENSED_TAG = "condensed"


def max_kb() -> int:
    """RECALL_NOTE_MAX_KB: the size past which a note is flagged. 0 turns the warning off."""
    try:
        return max(int(os.environ.get("RECALL_NOTE_MAX_KB", DEFAULT_MAX_KB)), 0)
    except ValueError:
        return DEFAULT_MAX_KB


def is_note(source: str, tags: list[str] | None) -> bool:
    return source.startswith(NOTE_PREFIXES) or any(t in NOTE_TAGS for t in tags or [])


# ----- finding them ----------------------------------------------------------

@dataclass(frozen=True)
class Sized:
    source: str
    title: str
    chunks: int
    chars: int              # of the text as written: stored characters less the overlap between chunks

    @property
    def kb(self) -> int:
        return round(self.chars / 1000)


def sizes(rows: list[dict]) -> list[Sized]:
    """From aggregate rows {_id, title, chunks, chars}: the notes among them, largest first."""
    out = [Sized(r["_id"], r.get("title") or r["_id"], r["chunks"], max(r["chars"] - chunk.OVERLAP * (r["chunks"] - 1), 0))
           for r in rows if is_note(r["_id"], r.get("tags"))]
    return sorted(out, key=lambda s: -s.chars)


def oversized(settings: Settings, limit_kb: int | None = None) -> list[Sized]:
    """Notes past the limit, largest first. Nothing when the limit is 0."""
    limit_kb = max_kb() if limit_kb is None else limit_kb
    if not limit_kb:
        return []
    pipeline = [
        {"$match": {"tags": {"$nin": ["vault", "event", "memory"]},
                    "$or": [{"tags": {"$in": list(NOTE_TAGS)}},
                            {"source": {"$regex": "^(?:" + "|".join(NOTE_PREFIXES) + ")"}}]}},
        {"$group": {"_id": "$source", "title": {"$first": "$title"}, "tags": {"$first": "$tags"},
                    "chunks": {"$sum": 1}, "chars": {"$sum": {"$strLenCP": "$text"}}}},
        # stored characters overcount by the overlap; filter loosely here, exactly in sizes()
        {"$match": {"chars": {"$gt": limit_kb * 1000}}},
    ]
    return [s for s in sizes(list(db.chunks(settings).aggregate(pipeline))) if s.chars > limit_kb * 1000]


# ----- reading one back --------------------------------------------------------

def rejoin(pieces: list[str], overlap: int = chunk.OVERLAP) -> str:
    """The text chunk.split() cut into pieces, without the overlap it repeated at each boundary."""
    if not pieces:
        return ""
    out, prev = pieces[0], pieces[0]
    for piece in pieces[1:]:
        tail = prev[-overlap:] if overlap else ""
        out += piece[len(tail):] if tail and piece.startswith(tail) else "\n\n" + piece
        prev = piece
    return out


def text_of(docs: list[dict]) -> str:
    return rejoin([d["text"] for d in sorted(docs, key=lambda d: d["chunk_index"])])


# ----- the model ---------------------------------------------------------------

SYSTEM = """You condense one note from a person's private knowledge base. Assistants wrote it over \
many sessions, each adding what it did, so it holds the current state of things next to steps that \
were later undone, repeats, and logs of how something was found out.

Rewrite it as the note a careful assistant would keep today:
- Keep every lasting fact: names, versions, paths, commands, ids, settings, URLs, dates of \
decisions, and the reason behind each decision. Keep what is still unfinished or waiting.
- Where the note says something changed, keep only how it is now, with the date it changed when \
the note gives one. Drop the steps that led there unless they explain a decision or warn about a \
trap that could happen again.
- Drop repeats, session-by-session narration, and anything the note itself says is obsolete.
- Keep the note's own headings and order where they still fit, and its plain Markdown style.
- Never add anything the note does not say. Never write a secret the note does not already show.
- Aim for at most {target:,} characters. Return only the condensed note, no preamble."""


def target_chars(chars: int, limit_kb: int) -> int:
    """How long the condensed note should be: a third of the note, and at most half the limit."""
    cap = (limit_kb or DEFAULT_MAX_KB) * 1000 // 2
    return max(MIN_TARGET, min(chars // 3, cap))


def prompt(title: str, source: str, text: str) -> str:
    return f"Title: {title}\nSource: {source}\n\n<note>\n{text}\n</note>"


# ----- condensing and restoring -------------------------------------------------

@dataclass(frozen=True)
class Result:
    source: str
    before: int             # characters
    after: int
    chunks: int


def condense(
    settings: Settings, source: str, ask: Callable[[str, str, dict | None], str], model: str,
    limit_kb: int | None = None, now: datetime | None = None,
) -> Result:
    """Condense one stored note and keep its original. Raises LookupError for an unknown source,
    ValueError for one that is not a note or an answer that will not do."""
    from . import sync

    coll, originals = db.chunks(settings), db.originals(settings)
    docs = list(coll.find({"source": source}, {"embedding": 0}))
    if not docs:
        raise LookupError(f"nothing stored under {source} (ids are in `recall list`)")
    first = min(docs, key=lambda d: d["chunk_index"])
    tags = list(first.get("tags") or [])
    if "vault" in tags or "event" in tags or not is_note(source, tags):
        raise ValueError(f"{source} is not a note; only notes kept by assistants are condensed "
                         f"(memory-note files, note:..., session:...)")
    text = text_of(docs)
    target = target_chars(len(text), max_kb() if limit_kb is None else limit_kb)
    answer = ask(SYSTEM.format(target=target), prompt(first.get("title", source), source, text), None).strip()
    if not answer:
        raise ValueError("the model returned nothing; the note was left as it is")
    if len(answer) >= len(text) * SHRINK:
        raise ValueError(f"the model's version ({len(answer):,} characters) is hardly shorter than the note "
                         f"({len(text):,}); the note was left as it is")
    secret = sync.find_secret(answer)
    if secret:
        raise ValueError(f"the condensed note looks like it holds a secret ({secret}); the note was left as it is")

    now = now or datetime.now(timezone.utc)
    full = list(coll.find({"source": source}))
    # Condensed before and unchanged since: the true original is already kept. Otherwise (first time,
    # or a synced file saved whole again) the stored text is the original.
    if not first.get("condensed") or not originals.find_one({"source": source}, {"_id": 1}):
        originals.delete_many({"source": source})
        originals.insert_many([{**d, "kept": {"at": now, "chars": len(text)}} for d in full])
    extra = {"condensed": {"at": now, "from_chars": len(text), "model": model}}
    if first.get("sync"):
        extra["sync"] = first["sync"]       # `recall sync` leaves it until the file changes
    title = first.get("title") or source
    new_tags = sorted({*tags, CONDENSED_TAG})
    _, n = ingest.store(settings, source, title, answer, new_tags, extra=extra)
    return Result(source, len(text), len(answer), n)


def restore(settings: Settings, source: str) -> int:
    """Put a condensed note's original back. Returns how many chunks came back (0: none kept)."""
    originals = db.originals(settings)
    docs = list(originals.find({"source": source}))
    if not docs:
        return 0
    for d in docs:
        d.pop("kept", None)
        d.pop("_id", None)
    coll = db.chunks(settings)
    coll.delete_many({"source": source})
    coll.insert_many(docs)
    originals.delete_many({"source": source})
    return len(docs)


def kept(settings: Settings) -> list[dict]:
    """The originals kept, one row per note: {_id: source, title, chunks, at, chars}."""
    pipeline = [
        {"$group": {"_id": "$source", "title": {"$first": "$title"}, "chunks": {"$sum": 1},
                    "at": {"$first": "$kept.at"}, "chars": {"$first": "$kept.chars"}}},
        {"$sort": {"at": -1}},
    ]
    return list(db.originals(settings).aggregate(pipeline))
