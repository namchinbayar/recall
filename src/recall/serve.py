"""`recall serve`: answer "what do I know about this?" over a local socket.

Some programs want recall on every turn, not as a tool the model may or may
not call: Hermes's memory provider asks before each reply. Starting recall for
each question costs a Proton Pass secret lookup and a few seconds, and handing those
programs the database keys would spread secrets around. So one long-running
process holds the connections and listens on a Unix socket that only this
user can open ($XDG_RUNTIME_DIR/recall.sock).

One JSON object per line in, one per line out:

    {"op": "ping"}
    {"op": "context", "query": "...", "limit": 4, "min_score": 0.55,
     "max_chars": 400, "include_events": true, "session_id": "...",
     "exclude_tags": ["hermes-memory", "desktop-notification", "digest"]}

`context` turns the message into one to three searches (rewrite.py), runs the
normal hybrid search for each, keeps only hits the reranker scores at or above
`min_score`, and returns them as short excerpts: {"ok": true, "count": 2, "text": "...", "scores": [0.91, 0.74]};
count 0 means nothing relevant enough, which is the common and correct answer
for small talk. With `include_events`, past Hermes exchanges can come back
too; `exclude_tags` keeps whole kinds of material (notifications, say) out of
the search, and `session_id` leaves out exchanges from the conversation that
is asking, which it already has in front of it. The encrypted vault is never
searched.

    {"op": "store", "message": "...", "response": "...", "session_id": "...", "platform": "cli"}

`store` saves one finished exchange as an event in this server's own database,
without Kafka. It is refused unless RECALL_SERVE_STORE is set: the main
instance gets its Hermes exchanges from the gateway hook and the stream, so
only an instance with no stream (the private one) turns this on.

Two more fields make `context` behave like memory in a long conversation:
`seen` lists the ids of items this conversation was already given (each reply
carries its items' `ids`), so the same excerpt is not handed over on every
turn; and `previous` is the user's message before this one, which is searched
together with a short follow-up ("and the other one?") that says nothing alone.

    {"op": "turn", "message": "...", "response": "...", "session_id": "...", "platform": "cli"}
    {"op": "profile"}
    {"op": "status"}

`turn` keeps one finished exchange, whole, for `recall learn` (learn.py); it is
not searched and costs no embedding. "agent": "claude" marks one from a Claude
Code session, whose `platform` is the folder it ran in. `profile` returns the standing profile
that `recall learn` maintains, and `status` a few counts for a status line.

`exclude_sources` is a list of source prefixes to leave out, for a caller that
already has that material at hand: Claude Code working in a project sends
"file:<that folder>/", since it reads those files itself and an excerpt of one
would only take a place from something it cannot see.

`context` replies also carry `items`, the same hits as structured objects
({label, date, source, text, score}) for callers that render them rather than
paste them into a prompt (the private homepage's detail drawers), and `queries`,
what was searched for.

`folder` is the folder the asking session runs in ("~/Projects/recall"). A
message typed inside a project rarely names it ("could the layout be simpler?"),
so the project's name is searched with it.

    {"op": "open_items", "days": 14, "limit": 30}

`open_items` reads the session notes of the last `days` days (default 14, at
most 90), newest first, and returns the bullets under each note's "## Still
open" heading, without the ones a later session settled (openitems.py):
{"ok": true, "notes": [{source, title, date, folder, kind, items: [...],
ids: [...], kinds: [...]}], "hidden": 0}. Each item's kind is step, todo,
waiting, check, idea or other; steps come first, and unverified caveats and
ideas older than a week are left out unless "all" is true (`hidden` counts
them). "kinds": ["step"] keeps only those.
Notes with nothing open are left out. It only reads.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import socketserver
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from . import openitems, rewrite, search
from .openitems import rejoin, still_open  # noqa: F401  (their old home; other modules and tests reach them here)
from .agent.tools import excerpt
from .config import Settings
from .stream import spool

MAX_QUERY = 1_000
MAX_STORE = 6_000    # characters kept from each side of a stored exchange
# Candidates sent to the reranker for each search. It was 12, to save tokens; measured 2026-11-30 on
# 46 everyday prompts, 12 recalled the right note for 31, 30 for 35 and 60 for 36, at 0.26, 0.29 and
# 0.32 seconds a prompt. The note is often there and simply not among the first twelve.
POOL = 40
LIMITS = {"limit": (1, 10, 4), "max_chars": (100, 2_000, 400)}   # (min, max, default)
MIN_SCORE = 0.55   # measured: relevant prompts score 0.6+ at the top, unrelated ones 0.3 to 0.45
FOLLOW_UP_WORDS = 8  # a message shorter than this is searched together with the one before it
SHORT_WORDS, SHORT_EXTRA = 4, 0.10   # a question this short says little, so a hit has to score this much more
MAX_SEEN = 400
MAX_AWAY = 8         # source prefixes one request may leave out


def socket_path() -> Path:
    if path := os.environ.get("RECALL_SOCKET"):
        return Path(path)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return (Path(runtime) if runtime else spool.STATE_DIR) / "recall.sock"


def _clamp(req: dict, key: str) -> int:
    low, high, default = LIMITS[key]
    try:
        return min(max(int(req.get(key, default)), low), high)
    except (TypeError, ValueError):
        return default


def hit_id(h: search.Hit) -> str:
    return f"{h.source}#{h.chunk_index}"


def plain_socket_path(main: Path) -> Path:
    """The second socket: what is asked on it is never handed to the rewrite model (rewrite.py)."""
    if path := os.environ.get("RECALL_SOCKET_PLAIN"):
        return Path(path)
    return main.with_name(f"{main.stem}-plain{main.suffix}")


def _searches(settings: Settings, query: str, previous: str, folder: str, whole: str, model: bool = True) -> list[str]:
    def profile_text() -> str:
        try:
            return str(profile(settings).get("text") or "")
        except Exception:               # no profile is no reason to recall nothing
            return ""

    return rewrite.queries(query, previous, folder, whole, profile_text, model=model)


def _find_each(run: Callable[[str], list[search.Hit]], queries: list[str]) -> list[tuple[search.Hit, str]]:
    """Every search's hits with the search that found each, a chunk once and with its best score.
    One search: best first. Several: the best hit of each search first, so that a message about
    two things gets both and the stronger subject cannot take every place, then the rest by score."""
    if len(queries) == 1:
        return [(h, queries[0]) for h in run(queries[0])]
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        found = list(pool.map(run, queries))
    best: dict[str, tuple[search.Hit, str]] = {}
    for q, hits in zip(queries, found):
        for h in hits:
            if hit_id(h) not in best or h.score > best[hit_id(h)][0].score:
                best[hit_id(h)] = (h, q)
    first = dict.fromkeys(hit_id(hits[0]) for hits in found if hits)
    rest = sorted((pair for key, pair in best.items() if key not in first), key=lambda pair: pair[0].score, reverse=True)
    return [best[key] for key in first] + rest


def context(settings: Settings, req: dict, find: Callable[..., list[search.Hit]] | None = None,
            searches: Callable[..., list[str]] | None = None) -> dict:
    """`searches` turns the message into what is searched for (rewrite.py); `find` runs one search."""
    empty = {"ok": True, "count": 0, "text": "", "scores": [], "ids": [], "items": [], "queries": []}
    query = " ".join(str(req.get("query") or "").split())[:MAX_QUERY]
    if not query:
        return empty
    previous = " ".join(str(req.get("previous") or "").split())[:300]
    folder = " ".join(str(req.get("folder") or "").split())[:200]
    whole = query
    if previous and previous != query and len(query.split()) < FOLLOW_UP_WORDS:
        whole = f"{previous} {query}"[:MAX_QUERY]
    limit, max_chars = _clamp(req, "limit"), _clamp(req, "max_chars")
    try:
        min_score = float(req.get("min_score", MIN_SCORE))
    except (TypeError, ValueError):
        min_score = MIN_SCORE
    if len(whole.split()) < SHORT_WORDS:        # "and why?" matches a little of everything
        min_score += SHORT_EXTRA
    skip = {str(t) for t in req.get("exclude_tags") or []}
    session = str(req.get("session_id") or "")
    seen = {str(i) for i in (req.get("seen") or [])[:MAX_SEEN]}
    listed = req.get("exclude_sources")
    away = tuple(p for p in (listed if isinstance(listed, list) else [])[:MAX_AWAY] if isinstance(p, str) and p)
    if searches is None:                        # "rewrite": false keeps this message away from the model
        searches = _searches if req.get("rewrite") is not False else functools.partial(_searches, model=False)
    asked = [q[:MAX_QUERY] for q in searches(settings, query, previous, folder, whole)]
    if not asked:                               # the message names nothing recall could hold
        return empty

    def run(q: str) -> list[search.Hit]:
        return (find or search.search)(
            settings, q, limit=limit * 2 + min(len(seen), limit) + (limit if away else 0),
            include_events=bool(req.get("include_events")),
            pool=POOL, exclude_tags=sorted(skip), cap=2,
        )

    keep, per_source = [], {}
    for h, q in _find_each(run, asked):     # best first; at most two excerpts from one source
        if h.score < min_score or skip & set(h.tags) or per_source.get(h.source, 0) >= 2:
            continue
        if session and h.session == session:    # the asking conversation's own earlier turns
            continue
        if hit_id(h) in seen:                   # already in front of this conversation
            continue
        if away and h.source.startswith(away):  # material the caller has at hand
            continue
        per_source[h.source] = per_source.get(h.source, 0) + 1
        keep.append((h, q))
        if len(keep) == limit:
            break
    keep.sort(key=lambda pair: pair[0].score, reverse=True)     # several searches took turns: best first again
    lines, items = [], []
    for h, q in keep:
        day = f"{h.created_at.astimezone():%Y-%m-%d}" if h.created_at else ""
        text = h.text
        if "memory" in h.tags:
            label = "learned from a chat" if "learned" in h.tags else "memory"
        elif {"event", "hermes"} <= set(h.tags):
            label, text = "earlier Hermes chat", text.partition("\n")[2] or text    # drop the "[time] hermes / platform" line
        else:
            label = h.title
        when = f", {day}" if day and day not in label else ""
        clip = ' '.join(excerpt(text, q, max_chars).split())
        lines.append(f"- {label}{when}: {clip}")
        items.append({"label": label, "date": day or None, "source": h.source, "text": clip, "score": round(h.score, 3)})
    return {"ok": True, "count": len(keep), "text": "\n".join(lines), "scores": [round(h.score, 3) for h, _ in keep],
            "ids": [hit_id(h) for h, _ in keep], "items": items, "queries": asked}


def turn(settings: Settings, req: dict, record: Callable[[dict], str] | None = None) -> dict:
    """Keep one finished exchange for `recall learn`. An exchange that looks like it holds a
    secret is not kept: the event stream's 500-character copy is all recall has of it."""
    from . import learn, sync

    doc = learn.turn_doc(str(req.get("session_id") or ""), str(req.get("message") or ""), str(req.get("response") or ""),
                         datetime.now(timezone.utc), str(req.get("platform") or "") or None, str(req.get("agent") or "") or None)
    if doc is None:
        return {"ok": True, "kept": "empty"}
    if sync.find_secret(f"{doc['message']}\n{doc['response']}"):
        return {"ok": True, "kept": "secret"}
    return {"ok": True, "kept": (record or learn.Store(settings).record_turn)(doc)}


_profile_cache: dict = {"at": 0.0, "value": None}


def profile(settings: Settings, load: Callable[[Settings], dict | None] | None = None) -> dict:
    """The standing profile, read from the database at most once a minute."""
    from . import learn

    now = time.monotonic()
    if load is not None or now - _profile_cache["at"] > 60:
        doc = (load or learn.profile)(settings)
        value = {"text": doc["text"], "written": doc["written"].isoformat()} if doc else {"text": ""}
        if load is not None:
            return {"ok": True, **value}
        _profile_cache.update(at=now, value=value)
    return {"ok": True, **_profile_cache["value"]}


def status(settings: Settings) -> dict:
    """Counts for a status line: what recall has learned and when it last looked."""
    from . import db

    chunks = db.chunks(settings)
    last = db.state(settings).find_one({"_id": {"$regex": "^session:"}}, sort=[("at", -1)])
    prof = db.state(settings).find_one({"_id": "profile"}) or {}
    return {
        "ok": True,
        "memories": chunks.count_documents({"tags": "memory"}),
        "learned": chunks.count_documents({"tags": {"$all": ["memory", "learned"]}}),
        "retired": db.retired(settings).estimated_document_count(),
        "unread_turns": db.turns(settings).count_documents({"learned": False}),
        "last_read": last["at"].isoformat() if last and last.get("at") else None,
        "profile_written": prof["written"].isoformat() if prof.get("written") else None,
    }


OPEN_DAYS = (1, 90, 14)      # (min, max, default) for open_items
# Notes in one answer. A busy fortnight leaves well over a hundred sessions with something open,
# so the ceiling is high: a caller that shows the whole list (the app, `recall open`) asks for it.
OPEN_LIMIT = (1, 1000, 30)
_TITLE_DAY = re.compile(r"\s*\(\d{4}-\d{2}-\d{2}\)$")


def _bounded(req: dict, key: str, bounds: tuple[int, int, int]) -> int:
    low, high, default = bounds
    try:
        return min(max(int(req.get(key, default)), low), high)
    except (TypeError, ValueError):
        return default


def open_items(settings: Settings, req: dict, now: datetime | None = None,
               load: Callable[[Settings, datetime], list[dict]] | None = None, store=None) -> dict:
    """What recent session notes left open and no later session settled (openitems.py). Read
    only; vault entries are never session notes. `ids` and `kinds` run parallel to `items`.

    In each note the owner's own steps come first and unverified caveats and ideas last; those
    two kinds are left out once they are older than a week unless the request says "all": true;
    `hidden` says how many were left out that way. "kinds": [...] keeps only the named kinds. `store` answers which items are closed and what
    kind each one is (default: the database)."""
    from datetime import timedelta

    days, limit = _bounded(req, "days", OPEN_DAYS), _bounded(req, "limit", OPEN_LIMIT)
    now = now or datetime.now(timezone.utc)
    sessions = openitems.read_notes((load or _note_chunks)(settings, now - timedelta(days=days)))
    store = store or openitems.Store(settings)
    ids = [i.id for s in sessions for i in s.items]
    gone = store.closed(ids) if ids else set()
    kind_of = store.kinds([s.source for s in sessions if s.items]) if ids else {}
    wanted = {str(k) for k in req["kinds"]} if isinstance(req.get("kinds"), list) and req["kinds"] else None
    everything = bool(req.get("all"))
    notes, hidden = [], 0
    for s in sessions:
        left = []
        for i in s.items:
            kind = kind_of.get(i.id, openitems.OTHER)
            if i.id in gone or (wanted is not None and kind not in wanted):
                continue
            if not everything and openitems.aged_out(kind, s.when, now):
                hidden += 1
                continue
            left.append((i.id, i.text))
        if not left:
            continue
        left = openitems.order(left, kind_of)
        notes.append({
            "source": s.source,
            "title": _TITLE_DAY.sub("", s.title.removeprefix("Session: ")).strip() or s.source,
            "date": s.when.isoformat() if s.when else None,
            "folder": s.folder,
            "kind": s.kind,
            "items": [text for _, text in left],
            "ids": [item_id for item_id, _ in left],
            "kinds": [kind_of.get(item_id, openitems.OTHER) for item_id, _ in left],
        })
    notes.sort(key=lambda n: n["date"] or "", reverse=True)
    return {"ok": True, "days": days, "notes": notes[:limit], "hidden": hidden}


def catch_up(settings: Settings, days: int = 7, now: datetime | None = None, with_profile: bool = True,
             load: Callable[[Settings, datetime], list[dict]] | None = None,
             load_profile: Callable[[Settings], dict | None] | None = None, store=None) -> str:
    """Plain text for an assistant picking up where the user's others left off: the profile,
    then every session note of the last `days` days (Claude Code and Hermes alike),
    newest first, each with what it left open."""
    from datetime import timedelta

    from . import learn

    days = min(max(int(days), 1), 60)
    now = now or datetime.now(timezone.utc)
    rows = (load or _note_chunks)(settings, now - timedelta(days=days))
    opened = {n["source"]: n for n in open_items(settings, {"days": days, "limit": 500}, now, lambda s, d: rows, store)["notes"]}
    firsts: dict[str, dict] = {}
    for r in rows:
        if r["source"] not in firsts or r.get("chunk_index", 0) < firsts[r["source"]].get("chunk_index", 0):
            firsts[r["source"]] = r
    out = []
    if with_profile:
        doc = (load_profile or learn.profile)(settings)
        if doc:
            out.append(f"# Who the user is (profile written {doc['written']:%Y-%m-%d})\n{doc['text'].strip()}")
    lines = []
    for r in sorted(firsts.values(), key=lambda r: r.get("created_at") or now, reverse=True):
        made = r.get("created_at")
        if isinstance(made, datetime) and made.tzinfo is None:
            made = made.replace(tzinfo=timezone.utc)
        day = f"{made.astimezone():%Y-%m-%d}" if isinstance(made, datetime) else "?"
        title = _TITLE_DAY.sub("", (r.get("title") or "").removeprefix("Session: ")).strip() or r["source"]
        where = "Hermes" if "hermes" in (r.get("tags") or []) else (
            ((r.get("session") or {}).get("cwd") or "").replace(str(Path.home()), "~") or "Claude Code")
        lines.append(f"- {day}  {title}  ({where}; {r['source']})")
        note = opened.get(r["source"]) or {}
        for item, item_id, kind in list(zip(note.get("items", []), note.get("ids", []), note.get("kinds", [])))[:4]:
            label = "" if kind == openitems.OTHER else f" ({openitems.KIND_NAMES[kind]})"
            lines.append(f"    open{label}: {item}  [{item_id}]")
    head = f"# Sessions in the last {days} day{'s' if days != 1 else ''}, newest first"
    out.append(f"{head}\n" + ("\n".join(lines) if lines else "none"))
    out.append("Search recall with a session's source id, or its title words, for the whole note. "
               "An open item that is done or dropped comes off the list by its id (close_open_item, or `recall open --done`).")
    return "\n\n".join(out)


def _note_chunks(settings: Settings, since: datetime) -> list[dict]:
    from . import db

    return list(db.chunks(settings).find(
        {"tags": "session-note", "created_at": {"$gte": since}},
        {"_id": 0, "source": 1, "title": 1, "chunk_index": 1, "text": 1, "created_at": 1, "tags": 1, "session": 1},
    ))


def store_enabled() -> bool:
    return os.environ.get("RECALL_SERVE_STORE", "").strip().lower() in ("1", "true", "yes", "on")


def exchange_event(req: dict, now_ms: int | None = None) -> dict | None:
    """The request as a stream event (the shape the gateway hook spools), or None when it is empty."""
    message = str(req.get("message") or "").strip()[:MAX_STORE]
    response = str(req.get("response") or "").strip()[:MAX_STORE]
    if not (message or response):
        return None
    now_ms = now_ms or int(time.time() * 1000)
    session_id = str(req.get("session_id") or "")
    platform = str(req.get("platform") or "") or None
    return {
        "event_id": hashlib.sha256(f"hermes\0{session_id}\0{message}\0{now_ms}".encode()).hexdigest()[:32],
        "source": "hermes",
        "kind": platform,
        "actor": None,
        "occurred_at": now_ms,
        "body": f"Me: {message}\nHermes: {response}",
        "meta": json.dumps({"session_id": session_id, "platform": platform}),
    }


def store(settings: Settings, req: dict, save: Callable[[Settings, list[dict]], int] | None = None) -> dict:
    if not store_enabled():
        return {"ok": False, "error": "store is off for this instance (RECALL_SERVE_STORE is not set)"}
    event = exchange_event(req)
    if event is None:
        return {"ok": True, "stored": 0}
    if save is None:
        from .stream import sink     # pulls in the Kafka client; only an instance that stores needs it
        save = sink.store
    return {"ok": True, "stored": save(settings, [event])}


def answer(
    settings: Settings, line: bytes | str, find: Callable[..., list[search.Hit]] | None = None,
    save: Callable[[Settings, list[dict]], int] | None = None, plain: bool = False,
) -> dict:
    """One request line to one response. Never raises: a bad request is an answer too.
    `plain` is a request that came in on the plain socket."""
    try:
        req = json.loads(line)
        if not isinstance(req, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        return {"ok": False, "error": f"bad request: {exc}"}
    if plain:
        req["rewrite"] = False
    try:
        if req.get("op") == "ping":
            return {"ok": True}
        if req.get("op") == "context":
            return context(settings, req, find)
        if req.get("op") == "store":
            return store(settings, req, save)
        if req.get("op") == "turn":
            return turn(settings, req)
        if req.get("op") == "profile":
            return profile(settings)
        if req.get("op") == "status":
            return status(settings)
        if req.get("op") == "open_items":
            return open_items(settings, req)
        return {"ok": False, "error": f"unknown op {req.get('op')!r}"}
    except Exception as exc:  # a database or Voyage error must not take the server down
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}


def run(settings: Settings, path: Path | None, echo: Callable[[str], None]) -> None:
    path = path or socket_path()
    plain_path = plain_socket_path(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            for line in self.rfile:
                if line.strip():
                    self.wfile.write(json.dumps(answer(settings, line, plain=self.server.plain)).encode() + b"\n")
                    self.wfile.flush()

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
        plain = False

    def listen(where: Path) -> Server:
        where.parent.mkdir(parents=True, exist_ok=True)
        where.unlink(missing_ok=True)       # left behind by a crash; a second live server would fail on bind anyway
        old = os.umask(0o177)               # the socket is born private: only this user may connect
        try:
            return Server(str(where), Handler)
        finally:
            os.umask(old)

    server, quiet = listen(path), listen(plain_path)
    quiet.plain = True
    threading.Thread(target=quiet.serve_forever, daemon=True).start()
    echo(f"listening on {path} (and {plain_path}, where no message goes to a model)")
    try:
        server.serve_forever()
    finally:
        for s, where in ((quiet, plain_path), (server, path)):
            s.server_close()
            where.unlink(missing_ok=True)
