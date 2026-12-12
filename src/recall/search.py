"""Search over stored chunks: hybrid retrieval, then a rerank, then a recency nudge.

1. Retrieve: `$rankFusion` merges Atlas Vector Search (meaning) with Atlas
   Search full text (exact words: names, ids, error strings) by reciprocal
   rank. Without the text index (or on a server that can't fuse) it falls
   back to vector search alone.
2. Rerank: Voyage's reranker reads the query next to each candidate and
   scores relevance directly, which beats either retriever's own score. By
   default the cluster does it, as a `$rerank` stage right after `$rankFusion`
   (Atlas Native Reranking), so the candidates never travel here to be sent
   out again. RECALL_RERANK_BACKEND=voyage calls Voyage's API from here instead,
   and a cluster that refuses `$rerank` falls back to that on its own.
3. Recency: a small bonus that halves every RECENCY_HALF_LIFE_DAYS, so of two
   equally relevant chunks the newer one wins. It never outweighs relevance.
   Feedback works the same way: a source assistants marked helpful gets a little
   more, one they marked misleading a little less (feedback.py).
4. Dated records: a session note says what was true on its day. When a newer
   source of another kind answers nearly as well, the session note goes below it.
5. One source, one place: a long note matching in five chunks would fill the
   page; by default only the best chunk of each source is returned.

Time words ("yesterday", "last week", "in October", "since 2026-11-20") are
read by when.parse and become a created_at window, in both retrievers. When
nothing is left of the query but the time ("what did I do yesterday"), there
is nothing to rank by meaning, so the window is listed newest first.

Vault entries are encrypted and must never surface here or in the agent.
"""

from __future__ import annotations

import math
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from pymongo.errors import OperationFailure

from . import db, embed, feedback as feedback_mod, when as when_mod
from .config import Settings, owner

RECENCY_WEIGHT = float(os.environ.get("RECALL_RECENCY_WEIGHT", "0.05"))
RECENCY_HALF_LIFE_DAYS = float(os.environ.get("RECALL_RECENCY_HALF_LIFE_DAYS", "30"))
PER_SOURCE = 1
RECORD_TAG = "session-note"     # a record of one day, never brought up to date afterwards
# How close a newer source must score for a session note to step below it. Measured with
# `recall eval` on 2026-11-26: outdated session notes led their replacements by 0.045 and 0.048,
# while a session note that was the right answer led the nearest newer note by 0.083.
RECORD_MARGIN = float(os.environ.get("RECALL_RECORD_MARGIN", "0.075"))
# A window listed without a subject: what they worked on first, then what they told an assistant, then the rest.
BROWSE_ORDER = ("session-note", "memory")
BROWSE_CHUNKS = 400     # read at most this many chunks of a window listed without a subject
# The fewest candidates the reranker reads. It was 30; measured with `recall eval` on 2026-11-30, 30 put
# the answer first for 114 of 122 questions and missed 2 outright, 60 put it first for 116 and missed none:
# the reranker ranks a right answer first when it gets to read it, so the first stage should hand it more.
POOL_FLOOR = 60


@dataclass
class Hit:
    source: str
    title: str
    chunk_index: int
    text: str
    score: float
    tags: list[str]
    created_at: datetime | None = None
    session: str | None = None   # events only: the conversation the exchange belongs to
    reranked: bool = False       # `score` is the cluster's $rerank score, not the retriever's


class Results(list):
    """Hits, and the time window the query named (None when it named none)."""
    window: when_mod.Window | None = None


def _date_range(window: when_mod.Window | None) -> dict:
    rng = {}
    if window and window.start:
        rng["$gte"] = window.start
    if window and window.end:
        rng["$lt"] = window.end
    return rng


def _excluded(tags: list[str] | None, include_events: bool, exclude_tags: list[str] | None = None) -> list[str]:
    base = ["vault"] if tags or include_events else ["vault", "event"]
    if not any(t.startswith("room:") for t in tags or ()):
        base.append("room")     # rooms' memories only when one room is asked for (rooms.py)
    return base + sorted(set(exclude_tags or ()) - set(base))


def vector_filter(tags: list[str] | None, include_events: bool, exclude_tags: list[str] | None = None,
                  window: when_mod.Window | None = None) -> dict:
    not_excluded = {"tags": {"$nin": _excluded(tags, include_events, exclude_tags)}}
    parts = [not_excluded]
    if tags:
        parts.append({"tags": {"$in": tags}})
    if rng := _date_range(window):
        parts.append({"created_at": rng})
    return {"$and": parts} if len(parts) > 1 else not_excluded


def text_stage(
    settings: Settings, query: str, tags: list[str] | None, include_events: bool, exclude_tags: list[str] | None = None,
    window: when_mod.Window | None = None,
) -> dict:
    compound: dict = {
        "should": [
            {"text": {"query": query, "path": "title", "score": {"boost": {"value": 2}}}},
            {"text": {"query": query, "path": "text"}},
        ],
        "minimumShouldMatch": 1,
        "mustNot": [{"in": {"path": "tags", "value": _excluded(tags, include_events, exclude_tags)}}],
    }
    filters = [{"in": {"path": "tags", "value": tags}}] if tags else []
    if rng := _date_range(window):
        filters.append({"range": {"path": "created_at", **{k.strip("$"): v for k, v in rng.items()}}})
    if filters:
        compound["filter"] = filters
    return {"$search": {"index": settings.text_index_name, "compound": compound}}


_PROJECT = {"$project": {
    "_id": 0, "source": 1, "title": 1, "chunk_index": 1, "text": 1, "tags": 1, "created_at": 1,
    "session": "$event.meta.session_id", "score": {"$meta": "score"},
}}


MAX_NATIVE_RERANK = 1000      # the most documents one $rerank stage accepts
RERANK_FIELD = "_rerank_text"


def _by_name_expr(field: dict | str, name: str) -> dict | str:
    """by_name as an aggregation expression: "the user" in `field` written as `name`, matched by
    the same pattern ($regexFindAll), so the cluster's reranker reads what Voyage's read before."""
    if not name or name == "the user":
        return field
    return {"$let": {
        "vars": {"src": field, "found": {"$regexFindAll": {"input": field, "regex": _THE_USER.pattern, "options": "i"}}},
        "in": {"$let": {
            "vars": {"acc": {"$reduce": {
                "input": "$$found",
                "initialValue": {"out": "", "at": 0},
                "in": {
                    "out": {"$concat": [
                        "$$value.out",
                        {"$substrCP": ["$$src", "$$value.at", {"$subtract": ["$$this.idx", "$$value.at"]}]},
                        {"$literal": name},
                        {"$cond": [{"$eq": [{"$arrayElemAt": ["$$this.captures", 0]}, None]}, "", "'s"]},
                    ]},
                    "at": {"$add": ["$$this.idx", {"$strLenCP": "$$this.match"}]},
                },
            }}},
            "in": {"$concat": ["$$acc.out", {"$substrCP": [
                "$$src", "$$acc.at", {"$subtract": [{"$strLenCP": "$$src"}, "$$acc.at"]}]}]},
        }},
    }}


def rerank_stages(settings: Settings, rerank_query: str, n: int) -> list[dict]:
    """The cluster reranks the first `n` candidates by `rerank_query`, reading title and text as
    Voyage's reranker did (with "the user" written as the owner's name, see by_name). The text it
    reads is built in a field of its own, since $rerank fails on a document missing its `path`."""
    text = {"$concat": [{"$ifNull": ["$title", ""]}, "\n", {"$ifNull": ["$text", ""]}]}
    return [
        {"$set": {RERANK_FIELD: _by_name_expr(text, owner())}},
        {"$rerank": {
            "query": {"text": rerank_query},
            "path": RERANK_FIELD,
            "numDocsToRerank": max(1, min(n, MAX_NATIVE_RERANK)),
            "model": settings.rerank_model,
        }},
    ]


def _pipelines(settings: Settings, query: str, vector: list[float], n: int, tags: list[str] | None,
               include_events: bool, exclude_tags: list[str] | None, window: when_mod.Window | None,
               rerank_query: str | None = None) -> tuple[list[dict], list[dict]]:
    """(fused, vector only) for one window; the window is applied inside both retrievers. With
    `rerank_query`, each ends in the cluster's $rerank and `score` is its relevance score."""
    vector_stage = {"$vectorSearch": {
        "index": settings.index_name,
        "path": "embedding",
        "queryVector": vector,
        "numCandidates": max(n * 20, 100),
        "limit": n,
        "filter": vector_filter(tags, include_events, exclude_tags, window),
    }}
    rerank = rerank_stages(settings, rerank_query, n) if rerank_query is not None else []
    fused = [
        {"$rankFusion": {"input": {"pipelines": {
            "vector": [vector_stage],
            "text": [text_stage(settings, query, tags, include_events, exclude_tags, window), {"$limit": n}],
        }}}},
        {"$limit": n},
        *rerank,
        _PROJECT,
    ]
    plain = [vector_stage, *rerank,
             _PROJECT if rerank else {"$project": {**_PROJECT["$project"], "score": {"$meta": "vectorSearchScore"}}}]
    return fused, plain


def _rerank_refused(exc: OperationFailure, rerank_query: str | None) -> bool:
    """The cluster would not run $rerank: not switched on, a model the tier lacks, a server too old."""
    return rerank_query is not None and "rerank" in str(exc.details or exc).lower()


# Set when the cluster first refuses $rerank: the rest of this process reranks through Voyage
# without asking again, so a long-running service pays the refused round trip once, not per search.
_refused = False


def _hits(rows, reranked: bool) -> list[Hit]:
    return [Hit(**d, reranked=reranked) for d in rows]


def _unindexed_date(exc: OperationFailure) -> bool:
    """An index built before created_at was a filter field (`recall init` adds it)."""
    return "created_at" in str(exc.details or exc)


def _in_window(h: Hit, window: when_mod.Window | None) -> bool:
    if window is None or h.created_at is None:
        return window is None
    at = h.created_at if h.created_at.tzinfo else h.created_at.replace(tzinfo=timezone.utc)
    return (window.start is None or at >= window.start) and (window.end is None or at < window.end)


def candidates(
    settings: Settings, query: str, vector: list[float], n: int, tags: list[str] | None, include_events: bool,
    exclude_tags: list[str] | None = None, window: when_mod.Window | None = None, rerank_query: str | None = None,
) -> list[Hit]:
    """The first `n` candidates of each database. With `rerank_query` the cluster reranks them and
    each hit says so (`reranked`); when it refuses, they come back as retrieved."""
    colls = db.search_collections(settings)
    found: list[Hit] = []
    for coll in colls:
        found += _from_one(coll, settings, query, vector, n, tags, include_events, exclude_tags, window, rerank_query)
    if len(colls) > 1:      # each database ranked its own; interleave so no reranker still sees best first
        found.sort(key=lambda h: h.score, reverse=True)
    return found


def _from_one(coll, settings, query, vector, n, tags, include_events, exclude_tags, window,
              rerank_query=None) -> list[Hit]:
    global _refused
    fused, plain = _pipelines(settings, query, vector, n, tags, include_events, exclude_tags, window, rerank_query)
    reranked = rerank_query is not None
    try:
        try:
            return _hits(coll.aggregate(fused), reranked)
        except OperationFailure as exc:
            if "HostUnreachable" in str(exc) or _rerank_refused(exc, rerank_query):
                raise
            if window is not None and _unindexed_date(exc):
                # The index cannot filter by date yet: fetch wider without the window and filter here.
                wide = _from_one(coll, settings, query, vector, n * 5, tags, include_events, exclude_tags, None,
                                 rerank_query)
                return [h for h in wide if _in_window(h, window)]
            # No text index yet, or a server without $rankFusion: vector search alone.
            print(f"hybrid search unavailable, using vector only: {exc.details or exc}", file=sys.stderr)
        return _hits(coll.aggregate(plain), reranked)
    except OperationFailure as exc:
        if not _rerank_refused(exc, rerank_query):
            raise
        if not _refused:
            print(f"recall: the cluster refused $rerank, reranking through Voyage instead "
                  f"(until restarted): {exc.details or exc}", file=sys.stderr)
            _refused = True
        return _from_one(coll, settings, query, vector, n, tags, include_events, exclude_tags, window, None)


def browse(settings: Settings, window: when_mod.Window, limit: int, tags: list[str] | None,
           include_events: bool, exclude_tags: list[str] | None = None) -> list[Hit]:
    """What a window holds, one chunk per source (the first), with no subject to rank by: session
    notes first, then memories, then everything else, each newest first."""
    match = vector_filter(tags, include_events, exclude_tags, window)
    found: list[Hit] = []
    for coll in db.search_collections(settings):
        rows = coll.find(match, {"_id": 0, "source": 1, "title": 1, "chunk_index": 1, "text": 1, "tags": 1,
                                 "created_at": 1, "event": 1}).sort("created_at", -1).limit(BROWSE_CHUNKS)
        for d in rows:
            session = ((d.pop("event", None) or {}).get("meta") or {}).get("session_id")
            found.append(Hit(**d, score=0.0, session=session))
    found.sort(key=lambda h: (h.created_at or datetime.min.replace(tzinfo=timezone.utc), -h.chunk_index), reverse=True)
    first: dict[str, Hit] = {}
    for h in found:
        if h.source not in first or h.chunk_index < first[h.source].chunk_index:
            first[h.source] = h
    def kind(h: Hit) -> int:
        return next((i for i, tag in enumerate(BROWSE_ORDER) if tag in h.tags), len(BROWSE_ORDER))

    out = sorted(first.values(), key=lambda h: h.created_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    out.sort(key=kind)          # stable: newest first within each kind
    for i, h in enumerate(out):
        h.score = round(1.0 - i / max(len(out), 1), 3)       # list order, shown as a score
    return out[:limit]


def per_source(hits: list[Hit], cap: int | None) -> list[Hit]:
    """Best first, at most `cap` chunks of any one source."""
    if not cap:
        return hits
    seen: dict[str, int] = {}
    out = []
    for h in hits:
        if seen.get(h.source, 0) < cap:
            seen[h.source] = seen.get(h.source, 0) + 1
            out.append(h)
    return out


def recency_bonus(created_at: datetime | None, now: datetime) -> float:
    if created_at is None or RECENCY_WEIGHT <= 0:
        return 0.0
    age_days = max((now - created_at).total_seconds() / 86400, 0)
    return RECENCY_WEIGHT * math.pow(0.5, age_days / RECENCY_HALF_LIFE_DAYS)


_THE_USER = re.compile(r"\bthe user('s)?(?![\w-])", re.I)


def by_name(text: str, name: str | None = None) -> str:
    """`text` with "the user" written as the owner's name (RECALL_OWNER), for the reranker only.

    Notes that assistants keep say "the user's watch"; a question says "what watch does Ada
    wear". The reranker reads the two as different people and scores the right note low
    (measured: 0.42 against 0.79 for the same question asked about "the user"). Query and
    candidates are both rewritten, so each side says the name. Nothing stored changes, and
    without RECALL_OWNER nothing is rewritten."""
    name = owner() if name is None else name
    if not name or name == "the user":
        return text
    return _THE_USER.sub(lambda m: name + ("'s" if m.group(1) else ""), text)


def rank(query: str, hits: list[Hit], limit: int, rerank_fn=None, now: datetime | None = None,
         feedback: dict[str, float] | None = None, feedback_weight: float | None = None) -> list[Hit]:
    """Order candidates by rerank score (or retrieval order) plus the recency bonus, plus
    `feedback_weight` times each source's feedback value (between -1 and 1) where it has one."""
    now = now or datetime.now(timezone.utc)
    if rerank_fn is not None and hits:
        scores = rerank_fn(by_name(query), [by_name(f"{h.title}\n{h.text}") for h in hits])
    else:
        scores = [1.0 / (60 + i) * 60 for i in range(len(hits))]  # keep retrieval order, scaled to ~1
    weight = feedback_mod.WEIGHT if feedback_weight is None else feedback_weight
    feedback = feedback or {}
    for h, s in zip(hits, scores):
        h.score = s + recency_bonus(h.created_at, now) + weight * feedback.get(h.source, 0.0)
    return sorted(hits, key=lambda h: h.score, reverse=True)[:limit]


def yield_to_newer(hits: list[Hit], margin: float | None = None) -> list[Hit]:
    """Session notes step below newer material that answers nearly as well. Best first in, best first out.

    A session note records what was found and decided on one day and is never brought up to date.
    A memory, a synced note or a saved page is kept as things are now: when something changes it
    is rewritten, replaced or retired. So when one of those is newer than a session note and
    scores within `margin` of it, the session note is the older account of the same thing; it
    is placed just under that source, where it still shows what was true then. A session note
    that answers clearly better, or that is the newest word on its subject, keeps its place.
    Events are dated records too and move nothing."""
    margin = RECORD_MARGIN if margin is None else margin
    if margin <= 0:
        return hits
    kept = [h for h in hits if h.created_at and RECORD_TAG not in h.tags and "event" not in h.tags]
    moved = False
    for r in hits:
        if RECORD_TAG not in r.tags or r.created_at is None:
            continue
        newer = [k.score for k in kept if r.score - margin <= k.score < r.score and k.created_at > r.created_at]
        if newer:
            r.score = max(newer) - 0.001
            moved = True
    return sorted(hits, key=lambda h: h.score, reverse=True) if moved else hits


def _reranker(settings: Settings, found: list[Hit]):
    """The scores the cluster gave, when it reranked every candidate; else Voyage's API, from here."""
    if found and all(h.reranked for h in found):
        return lambda q, docs: [h.score for h in found]
    return lambda q, docs: embed.rerank(settings, q, docs)


def _feedback(settings: Settings, hits: list[Hit]) -> dict[str, float]:
    """The feedback values of the candidates' sources; nothing when feedback is off or unreadable."""
    if not feedback_mod.WEIGHT or not hits:
        return {}
    try:
        return feedback_mod.scores(settings, [h.source for h in hits])
    except OperationFailure as exc:         # a search still answers without the nudge
        print(f"recall: feedback scores unavailable ({exc})", file=sys.stderr)
        return {}


def search(
    settings: Settings,
    query: str,
    limit: int = 5,
    tags: list[str] | None = None,
    include_events: bool = False,
    rerank: bool = True,
    pool: int | None = None,
    exclude_tags: list[str] | None = None,
    when: bool = False,
    since: datetime | None = None,
    until: datetime | None = None,
    cap: int | None = PER_SOURCE,
) -> Results:
    """Events (notifications, Hermes exchanges) are left out unless include_events
    is set or tags are given, so they don't crowd out saved material. `exclude_tags`
    drops chunks with any of those tags before ranking, so they take no place among
    the candidates. `pool` is how many candidates the reranker reads (default: four
    per result, at least POOL_FLOOR).

    `when` reads a time phrase out of the query (see when.py); `since` and `until`
    set the window directly and win over it. `cap` is how many chunks of one source
    may be returned (None: no limit)."""
    window, rest = when_mod.parse(query) if when else (None, query)
    if since or until:
        window = when_mod.Window(since or (window.start if window else None),
                                 until or (window.end if window else None), "")
    out = Results()
    out.window = window
    if window is not None and not when_mod.topical(rest):
        out += browse(settings, window, limit, tags, include_events, exclude_tags)
        return out
    query = rest if window is not None and rest else query
    vector = embed.embed_query(settings, query)
    n = max(pool, limit) if pool else max(limit * 4, POOL_FLOOR)
    use_rerank = rerank and bool(settings.rerank_model)
    native = use_rerank and settings.rerank_backend == "atlas" and not _refused
    found = candidates(settings, query, vector, n, tags, include_events, exclude_tags, window,
                       rerank_query=by_name(query) if native else None)
    ranked = rank(query, found, len(found), _reranker(settings, found) if use_rerank else None,
                  feedback=_feedback(settings, found))
    if use_rerank:          # without the reranker a score is a place in the list, and the margin means nothing
        ranked = yield_to_newer(ranked)
    out += per_source(ranked, cap)[:limit]
    return out


# ----- as-you-type suggestions ----------------------------------------------------------------
#
# The apps ask for these on every pause in typing, so they use the text index alone: no embedding,
# no reranker (both are billed per call), and the cluster answers them from memory it already has.
# The full search above still runs when he presses search.

SUGGEST_LIMIT = 8
SUGGEST_MIN_CHARS = 3       # two letters matched almost every title in a live try on 2026-12-12
_FUZZY_FROM = 4             # shorter words would match too much with a typo allowed


def suggest_stage(settings: Settings, query: str, include_events: bool, tags: list[str] | None = None) -> dict:
    """Titles that start with what was typed (the last word may be half done), and chunks that
    contain its whole words. A typo is forgiven once a word has _FUZZY_FROM letters."""
    fuzzy = {"fuzzy": {"maxEdits": 1, "prefixLength": 1}} if len(query) >= _FUZZY_FROM else {}
    words = query.split()
    whole = " ".join(words[:-1]) if len(words) > 1 else ""
    should: list[dict] = [
        {"autocomplete": {"query": query, "path": "title", "tokenOrder": "any",
                          "score": {"boost": {"value": 3}}, **fuzzy}},
        {"text": {"query": query, "path": "title", "score": {"boost": {"value": 2}}}},
        {"text": {"query": query, "path": "text", **fuzzy}},
    ]
    if whole:       # the words before the last are finished: they may match anywhere in the text
        should.append({"text": {"query": whole, "path": "text"}})
    compound: dict = {
        "should": should,
        "minimumShouldMatch": 1,
        "mustNot": [{"in": {"path": "tags", "value": _excluded(tags, include_events)}}],
    }
    if tags:
        compound["filter"] = [{"in": {"path": "tags", "value": tags}}]
    return {"$search": {"index": settings.text_index_name, "compound": compound}}


def suggest(settings: Settings, query: str, limit: int = SUGGEST_LIMIT, include_events: bool = False,
            tags: list[str] | None = None) -> list[Hit]:
    """Quick matches for a query that is still being typed, best first, one per source."""
    query = " ".join(query.split())
    if len(query) < SUGGEST_MIN_CHARS:
        return []
    pipeline = [suggest_stage(settings, query, include_events, tags), {"$limit": limit * 4}, _PROJECT]
    found: list[Hit] = []
    for coll in db.search_collections(settings):
        found += [Hit(**d) for d in coll.aggregate(pipeline)]
    found.sort(key=lambda h: h.score, reverse=True)
    return per_source(found, 1)[:limit]
