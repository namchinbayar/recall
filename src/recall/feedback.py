"""Feedback: an assistant says a search hit helped or misled, and later searches lean on that a little.

Every judgement is kept in the `feedback` collection (source, +1 or -1, the query, who, why, when),
so the score can be recomputed or tuned later. `source_scores` holds one running value per source,
between -1 and 1, moved by each judgement with a Rescorla-Wagner step:

    v <- v + ALPHA * (r - v)        r = +1 (helped) or -1 (misled)

so one vote is never decisive and a source that keeps helping approaches 1. Old judgements fade:
whenever the value is read or moved, it is first decayed toward 0 with a half-life of
HALF_LIFE_DAYS, so feedback from last season stops counting unless it is repeated.

Search adds WEIGHT * value to a hit's score (search.rank), on the same small scale as the recency
bonus: feedback breaks near-ties and pushes down sources that keep misleading, but relevance from
the reranker still decides the order. RECALL_FEEDBACK_WEIGHT=0 turns it off.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

from . import db
from .config import Settings

ALPHA = 0.2
HALF_LIFE_DAYS = float(os.environ.get("RECALL_FEEDBACK_HALF_LIFE_DAYS", "90"))
WEIGHT = float(os.environ.get("RECALL_FEEDBACK_WEIGHT", "0.05"))
# A source counts as misleading (and `recall doctor` names it) below this value, after at least
# MISLEADING_AFTER judgements. Nothing is ever retired or removed for it.
MISLEADING_BELOW = -0.6
MISLEADING_AFTER = 3
MAX_TEXT = 500          # longest query or reason kept with a judgement


@dataclass
class Score:
    source: str
    value: float          # decayed to now
    n: int
    updated_at: datetime


def decayed(value: float, since: datetime | None, now: datetime) -> float:
    if since is None or value == 0:
        return value
    days = max((now - since).total_seconds() / 86400, 0.0)
    return value * 0.5 ** (days / HALF_LIFE_DAYS)


def step(value: float, helpful: bool) -> float:
    """One Rescorla-Wagner update toward +1 or -1."""
    return value + ALPHA * ((1.0 if helpful else -1.0) - value)


def record(settings: Settings, source: str, helpful: bool, query: str | None = None, why: str | None = None,
           by: str | None = None, now: datetime | None = None) -> Score:
    """Keep one judgement and move the source's value. A source that is not stored is refused (ValueError)."""
    source = (source or "").strip()
    if "#" in source and source.rsplit("#", 1)[1].isdigit():      # a hit's id, source#chunk: the source is meant
        source = source.rsplit("#", 1)[0]
    if not source:
        raise ValueError("feedback needs the source id a search hit showed")
    if db.chunks(settings).find_one({"source": source}, {"_id": 1}) is None:
        raise ValueError(f"{source} is not stored; give the source id exactly as a search hit showed it")
    now = now or datetime.now(timezone.utc)
    db.feedback(settings).insert_one({
        "source": source, "helpful": bool(helpful), "query": (query or "")[:MAX_TEXT] or None,
        "why": (why or "")[:MAX_TEXT] or None, "by": by, "at": now,
    })
    old = db.source_scores(settings).find_one({"source": source}) or {}
    value = step(decayed(float(old.get("value", 0.0)), old.get("updated_at"), now), helpful)
    n = int(old.get("n", 0)) + 1
    db.source_scores(settings).update_one(
        {"source": source}, {"$set": {"value": value, "n": n, "updated_at": now}}, upsert=True)
    return Score(source, value, n, now)


def scores(settings: Settings, sources: list[str], now: datetime | None = None) -> dict[str, float]:
    """The decayed value of each of these sources that has feedback (others are left out)."""
    if not sources:
        return {}
    now = now or datetime.now(timezone.utc)
    rows = db.source_scores(settings).find({"source": {"$in": list(set(sources))}},
                                           {"_id": 0, "source": 1, "value": 1, "updated_at": 1})
    return {r["source"]: decayed(float(r.get("value", 0.0)), r.get("updated_at"), now) for r in rows}


def misleading(settings: Settings, now: datetime | None = None) -> list[Score]:
    """Sources judged misleading often enough that someone should replace or retire them."""
    now = now or datetime.now(timezone.utc)
    rows = db.source_scores(settings).find({"n": {"$gte": MISLEADING_AFTER}, "value": {"$lt": MISLEADING_BELOW}})
    out = [Score(r["source"], decayed(float(r["value"]), r.get("updated_at"), now), int(r["n"]), r.get("updated_at"))
           for r in rows]
    return sorted((s for s in out if s.value < MISLEADING_BELOW), key=lambda s: s.value)


def describe(score: Score) -> str:
    lean = "helpful" if score.value > 0 else "misleading" if score.value < 0 else "neutral"
    return f"{score.source} now leans {lean} ({score.value:+.2f} after {score.n} judgement{'s' if score.n != 1 else ''})"
