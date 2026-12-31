"""Categories: one of a fixed list on every memory, chosen at write time or by the backfill."""

import json
from datetime import datetime, timezone

import pytest

from recall import categories, db, embed, learn
from recall.agent import memory, tools


class Cursor(list):
    def sort(self, key, direction):
        return Cursor(sorted(self, key=lambda d: d.get(key) or datetime.min.replace(tzinfo=timezone.utc), reverse=direction < 0))

    def limit(self, n):
        return Cursor(self[:n]) if n else self


class Collection:
    """Enough of a pymongo collection for memories and their tags."""

    def __init__(self):
        self.docs: list[dict] = []

    @staticmethod
    def _match(doc: dict, query: dict) -> bool:
        for key, want in query.items():
            have = doc.get(key)
            if isinstance(want, dict):
                if "$in" in want and have not in want["$in"]:
                    return False
                if "$all" in want and not set(want["$all"]) <= set(have or []):
                    return False
                if "$nin" in want and set(want["$nin"]) & set(have or []):
                    return False
            elif key == "tags" and isinstance(want, str):
                if want not in (have or []):
                    return False
            elif have != want:
                return False
        return True

    def find(self, query, projection=None):
        return Cursor(dict(d) for d in self.docs if self._match(d, query))

    def find_one(self, query, projection=None):
        found = self.find(query)
        return found[0] if found else None

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def insert_many(self, docs):
        self.docs.extend(dict(d) for d in docs)

    def update_many(self, query, change):
        n = 0
        for d in self.docs:
            if self._match(d, query):
                d.update(change["$set"])
                n += 1
        return type("R", (), {"modified_count": n})()

    def delete_many(self, query):
        self.docs = [d for d in self.docs if not self._match(d, query)]
        return type("R", (), {"deleted_count": 0})()


class Settings:
    doc_model = "voyage-test"


S = Settings()


@pytest.fixture
def chunks(monkeypatch):
    coll, retired = Collection(), Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: coll)
    monkeypatch.setattr(db, "retired", lambda settings: retired)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: [[0.0] * 4 for _ in texts])
    return coll


def tags_of(coll, source):
    return coll.find_one({"source": source})["tags"]


def test_a_remembered_fact_carries_its_category_as_a_tag(chunks):
    source = memory.remember(S, "Sam's terminal is Ghostty.", ["setup"], category="stack")
    assert tags_of(chunks, source) == ["category:stack", "memory", "setup"]
    assert categories.of(tags_of(chunks, source)) == "stack"


def test_a_category_off_the_list_is_refused_before_anything_is_stored(chunks):
    with pytest.raises(ValueError, match="not a category"):
        memory.remember(S, "Sam's terminal is Ghostty.", category="gadgets")
    with pytest.raises(ValueError, match="not a category"):
        memory.remember(S, "Sam's terminal is Ghostty.", ["category:gadgets"])
    assert chunks.docs == []


def test_a_correction_keeps_the_category_unless_it_names_its_own(chunks):
    old = memory.remember(S, "Sam's terminal is Alacritty.", category="stack")
    new = memory.remember(S, "Sam's terminal is Ghostty.", replaces=old)
    assert categories.of(tags_of(chunks, new)) == "stack"
    newer = memory.remember(S, "Sam's laptop runs Ghostty.", replaces=new, category="devices")
    assert categories.of(tags_of(chunks, newer)) == "devices"


def test_counts_list_every_category_and_what_is_unsorted(chunks):
    memory.remember(S, "Sam's terminal is Ghostty.", category="stack")
    memory.remember(S, "Sam prefers short answers.", category="preferences")
    memory.remember(S, "Sam has a standing desk.")
    memory.remember(S, "Sam also uses tmux.", ["category:stack"])
    chunks.insert_one({"source": "memory:aaaaaaaaaaaa", "text": "x", "tags": ["memory", "room", "room:claude"]})
    found = categories.counts(S)
    assert list(found) == [*categories.NAMES, categories.NONE]
    assert (found["stack"], found["preferences"], found[categories.NONE]) == (2, 1, 1)


def test_recent_filters_by_category(chunks):
    memory.remember(S, "Sam's terminal is Ghostty.", category="stack")
    memory.remember(S, "Sam prefers short answers.", category="preferences")
    assert [r["text"] for r in memory.recent(S, 10, category="preferences")] == ["Sam prefers short answers."]
    with pytest.raises(ValueError, match="not a category"):
        memory.recent(S, 10, category="nope")


def test_assign_moves_a_memory_and_its_copies(chunks):
    a = memory.remember(S, "Sam has a standing desk.")
    chunks.insert_one({"source": "memory:bbbbbbbbbbbb", "text": "Sam has a standing desk.", "tags": ["memory"]})
    assert categories.assign(S, a, "places") == 2
    assert categories.of(tags_of(chunks, "memory:bbbbbbbbbbbb")) == "places"
    assert categories.assign(S, a, "devices") == 2 and categories.of(tags_of(chunks, a)) == "devices"
    with pytest.raises(ValueError, match="not a stored memory"):
        categories.assign(S, "memory:cccccccccccc", "stack")
    with pytest.raises(ValueError, match="goes on a memory"):
        categories.assign(S, "note:abc", "stack")


def test_backfill_sorts_only_what_has_no_category_and_skips_bad_answers(chunks):
    done = memory.remember(S, "Sam's terminal is Ghostty.", category="stack")
    a = memory.remember(S, "Sam has a standing desk.")
    b = memory.remember(S, "Sam walks every morning.")
    asked = []

    def model(system, prompt, schema):
        asked.append(prompt)
        return json.dumps({"sorted": [{"n": 1, "category": "devices"}, {"n": 2, "category": "astrology"}]})

    assert categories.backfill(S, model, lambda line: None) == (1, 1)
    assert len(asked) == 1 and "Ghostty" not in asked[0]
    assert categories.of(tags_of(chunks, a)) == "devices" and categories.of(tags_of(chunks, b)) is None
    assert categories.of(tags_of(chunks, done)) == "stack"


def test_backfill_leaves_a_category_chosen_while_the_model_was_asked(chunks):
    a = memory.remember(S, "Sam has a standing desk.")

    def model(system, prompt, schema):
        categories.assign(S, a, "places")                       # the app moves it mid-run
        return json.dumps({"sorted": [{"n": 1, "category": "devices"}]})

    assert categories.backfill(S, model, lambda line: None) == (0, 1)
    assert categories.of(tags_of(chunks, a)) == "places"


def test_classify_gives_none_for_a_reply_that_is_not_the_expected_json():
    assert categories.classify(lambda *a: "sorry", ["one", "two"]) == [None, None]
    assert categories.classify(lambda *a: "{}", []) == []


def test_the_remember_tool_takes_a_category_and_lists_show_it(chunks):
    out, bad = tools.run(S, "remember", {"fact": "Sam's terminal is Ghostty.", "category": "stack"})
    assert not bad and out.startswith("stored as memory:")
    for d in chunks.docs:
        d["created_at"] = datetime(2026, 12, 1, tzinfo=timezone.utc)
    listed, _ = tools.run(S, "list_memories", {"category": "stack"})
    assert "stack" in listed and "Ghostty" in listed
    assert tools.run(S, "list_memories", {"category": "money"})[0] == "no memories stored"


def test_learn_reads_each_facts_category_and_drops_one_off_the_list():
    p = learn.parse(json.dumps({"note_title": "", "note_body": "", "retire": [], "facts": [
        {"fact": "Sam  uses Ghostty.", "replaces": "", "category": "stack"},
        {"fact": "Sam likes tea.", "replaces": "", "category": "drinks"},
        {"fact": "Sam is tall.", "replaces": ""},
    ]}))
    assert p.categories == {"Sam uses Ghostty.": "stack"}
    assert [f for f, _ in p.facts] == ["Sam  uses Ghostty.", "Sam likes tea.", "Sam is tall."]
