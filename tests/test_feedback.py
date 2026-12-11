"""Feedback on search hits: kept, turned into a small bounded nudge, faded over time."""

from datetime import datetime, timedelta, timezone

import pytest

from recall import db, doctor, feedback, search
from recall.search import Hit

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
NOTE = "note:abc123"


class Collection:
    """Just enough of a pymongo collection: equality, $in, $gte and $lt on top-level fields."""

    def __init__(self, docs=()):
        self.docs = [dict(d) for d in docs]

    @staticmethod
    def _match(doc, query):
        for key, want in query.items():
            have = doc.get(key)
            if isinstance(want, dict):
                if "$in" in want and have not in want["$in"]:
                    return False
                if "$gte" in want and not (have is not None and have >= want["$gte"]):
                    return False
                if "$lt" in want and not (have is not None and have < want["$lt"]):
                    return False
            elif have != want:
                return False
        return True

    def find(self, query, projection=None):
        return [dict(d) for d in self.docs if self._match(d, query)]

    def find_one(self, query, projection=None):
        found = self.find(query)
        return found[0] if found else None

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if self._match(d, query):
                d.update(update["$set"])
                return
        if upsert:
            self.docs.append({**query, **update["$set"]})


@pytest.fixture
def store(monkeypatch):
    chunks = Collection([{"source": NOTE, "chunk_index": 0}, {"source": "memory:0123456789ab", "chunk_index": 0}])
    log, scores = Collection(), Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: chunks)
    monkeypatch.setattr(db, "feedback", lambda settings: log)
    monkeypatch.setattr(db, "source_scores", lambda settings: scores)
    return log, scores


def test_one_judgement_moves_the_value_by_alpha_and_is_kept_whole(store):
    log, scores = store
    score = feedback.record(None, NOTE, True, query="which terminal", why="right answer", by="U-me", now=NOW)
    assert (score.value, score.n) == (pytest.approx(feedback.ALPHA), 1)
    assert log.docs == [{"source": NOTE, "helpful": True, "query": "which terminal", "why": "right answer",
                         "by": "U-me", "at": NOW}]
    assert scores.docs == [{"source": NOTE, "value": pytest.approx(0.2), "n": 1, "updated_at": NOW}]


def test_repeated_judgements_approach_but_never_pass_one(store):
    for _ in range(30):
        score = feedback.record(None, NOTE, True, now=NOW)
    assert 0.99 < score.value < 1.0 and score.n == 30
    score = feedback.record(None, NOTE, False, now=NOW)
    assert 0.5 < score.value < 0.8          # one vote is never decisive


def test_old_feedback_fades_with_the_half_life(store):
    feedback.record(None, NOTE, False, now=NOW)
    later = NOW + timedelta(days=feedback.HALF_LIFE_DAYS)
    assert feedback.scores(None, [NOTE], now=later)[NOTE] == pytest.approx(-0.1)
    score = feedback.record(None, NOTE, False, now=later)        # the step starts from the faded value
    assert score.value == pytest.approx(-0.1 + 0.2 * (-1 + 0.1))


def test_a_hit_id_is_read_as_its_source_and_an_unknown_source_is_refused(store):
    log, _ = store
    assert feedback.record(None, f"{NOTE}#3", True, now=NOW).source == NOTE
    with pytest.raises(ValueError, match="not stored"):
        feedback.record(None, "https://nowhere.example", True, now=NOW)
    with pytest.raises(ValueError):
        feedback.record(None, "  ", True, now=NOW)
    assert len(log.docs) == 1


def test_scores_leave_out_sources_without_feedback(store):
    feedback.record(None, NOTE, True, now=NOW)
    assert feedback.scores(None, [NOTE, "memory:0123456789ab"], now=NOW) == {NOTE: pytest.approx(0.2)}
    assert feedback.scores(None, [], now=NOW) == {}


def test_misleading_needs_several_judgements_and_ignores_faded_ones(store):
    _, scores = store
    for _ in range(2):
        feedback.record(None, NOTE, False, now=NOW)
    assert feedback.misleading(None, NOW) == []                   # two votes: not yet
    for _ in range(4):
        feedback.record(None, NOTE, False, now=NOW)
    assert [s.source for s in feedback.misleading(None, NOW)] == [NOTE]
    assert feedback.misleading(None, NOW + timedelta(days=365)) == []


def test_doctor_names_a_misleading_source_without_alerting(store):
    for _ in range(6):
        feedback.record(None, NOTE, False, now=NOW)
    check = doctor.check_feedback(None, NOW)
    assert not check.ok and check.warn and not check.failed and NOTE in check.detail
    assert doctor.check_feedback(None, NOW + timedelta(days=365)).ok


# ----- ranking ---------------------------------------------------------------------

def hit(source, title, created=NOW):
    return Hit(source=source, title=title, chunk_index=0, text="", score=0.0, tags=[], created_at=created)


def test_feedback_breaks_near_ties_only():
    a, b = hit("a", "a"), hit("b", "b")
    near = lambda q, docs: [0.80, 0.79]
    assert search.rank("q", [a, b], 2, near, now=NOW, feedback={"b": 1.0}, feedback_weight=0.05)[0].title == "b"
    assert search.rank("q", [a, b], 2, near, now=NOW, feedback={"a": -1.0}, feedback_weight=0.05)[0].title == "b"
    far = lambda q, docs: [0.80, 0.60]
    assert search.rank("q", [a, b], 2, far, now=NOW, feedback={"b": 1.0, "a": -1.0}, feedback_weight=0.05)[0].title == "a"


def test_weight_zero_changes_nothing():
    a, b = hit("a", "a"), hit("b", "b")
    ranked = search.rank("q", [a, b], 2, lambda q, d: [0.80, 0.79], now=NOW, feedback={"b": 1.0}, feedback_weight=0.0)
    assert [h.title for h in ranked] == ["a", "b"] and ranked[0].score == pytest.approx(0.80 + search.recency_bonus(NOW, NOW))


def test_search_survives_a_failed_feedback_read(monkeypatch):
    def boom(settings, sources, now=None):
        raise search.OperationFailure("no source_scores")
    monkeypatch.setattr(search.feedback_mod, "scores", boom)
    assert search._feedback(None, [hit("a", "a")]) == {}
    monkeypatch.setattr(search.feedback_mod, "WEIGHT", 0.0)
    monkeypatch.setattr(search.feedback_mod, "scores", lambda *a, **k: pytest.fail("read with feedback off"))
    assert search._feedback(None, [hit("a", "a")]) == {}
