"""Corrections: `remember(..., replaces=)` stores the new fact and retires the one it corrects."""

import pytest

from recall import db, embed
from recall.agent import memory, tools

OLD = "memory:0123456789ab"


class Result:
    def __init__(self, n: int):
        self.deleted_count = n


class Collection:
    """Just enough of a pymongo collection for agent/memory.py: equality filters on top-level fields."""

    def __init__(self):
        self.docs: list[dict] = []

    @staticmethod
    def _match(doc: dict, query: dict) -> bool:
        for key, want in query.items():
            if isinstance(want, dict) and "$all" in want:
                if not set(want["$all"]).issubset(doc.get(key, [])):
                    return False
                continue
            if isinstance(want, dict):              # {"$in": [...]}, the only operator used here
                if doc.get(key) not in want["$in"]:
                    return False
            elif key == "tags" and isinstance(want, str):
                if want not in doc.get("tags", []):
                    return False
            elif doc.get(key) != want:
                return False
        return True

    def find(self, query, projection=None):
        return [dict(d) for d in self.docs if self._match(d, query)]

    def find_one(self, query, projection=None):
        found = self.find(query)
        return found[0] if found else None

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def insert_many(self, docs):
        self.docs.extend(dict(d) for d in docs)

    def delete_many(self, query):
        keep = [d for d in self.docs if not self._match(d, query)]
        n, self.docs = len(self.docs) - len(keep), keep
        return Result(n)


@pytest.fixture
def store(monkeypatch):
    chunks, retired = Collection(), Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: chunks)
    monkeypatch.setattr(db, "retired", lambda settings: retired)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: [[0.0] * 4 for _ in texts])
    chunks.insert_one({"source": OLD, "chunk_index": 0, "text": "Sam's terminal is Alacritty.", "tags": ["memory"]})
    return chunks, retired


class Settings:
    doc_model = "voyage-test"


def sources(coll: Collection) -> set[str]:
    return {d["source"] for d in coll.docs}


def test_a_correction_stores_the_new_fact_and_retires_the_old_one(store):
    chunks, retired = store
    new = memory.remember(Settings(), "Sam's terminal is WezTerm.", ["setup"], replaces=OLD)
    assert sources(chunks) == {new} and sources(retired) == {OLD}
    assert chunks.docs[0]["replaces"] == OLD and memory.replaced(chunks.docs[0]) == OLD
    stamp = retired.docs[0]["retired"]
    assert (stamp["why"], stamp["by"]) == (memory.REPLACED, new)          # the same record `recall learn` leaves


def test_a_replaced_memory_can_be_restored(store):
    chunks, retired = store
    new = memory.remember(Settings(), "Sam's terminal is WezTerm.", replaces=OLD)
    assert memory.restore(Settings(), OLD) == 1
    assert sources(chunks) == {OLD, new} and retired.docs == []
    assert "retired" not in next(d for d in chunks.docs if d["source"] == OLD)


@pytest.mark.parametrize("bad, words", [
    ("note:abc", "memory id"), ("memory:XYZ", "memory id"), ("https://example.com", "memory id"),
    ("memory:ffffffffffff", "not a stored memory"),
])
def test_only_a_stored_memory_can_be_replaced_and_nothing_is_written_otherwise(store, bad, words):
    chunks, retired = store
    with pytest.raises(ValueError, match=words):
        memory.remember(Settings(), "Sam's terminal is WezTerm.", replaces=bad)
    assert sources(chunks) == {OLD} and retired.docs == []


def test_an_already_retired_memory_cannot_be_replaced_again(store):
    memory.remember(Settings(), "Sam's terminal is WezTerm.", replaces=OLD)
    with pytest.raises(ValueError, match="not a stored memory"):
        memory.remember(Settings(), "Sam's terminal is Ghostty.", replaces=OLD)


def test_a_secret_is_refused_before_anything_is_retired(store):
    chunks, retired = store
    with pytest.raises(ValueError):
        memory.remember(Settings(), "The Atlas password is mongodb+srv://sam:hunter2@cluster0.example.net", replaces=OLD)
    assert sources(chunks) == {OLD} and retired.docs == []


def test_without_replaces_nothing_is_retired(store):
    chunks, retired = store
    memory.remember(Settings(), "Sam drinks tea.")
    assert len(chunks.docs) == 2 and retired.docs == [] and "replaces" not in chunks.docs[1]


def test_the_tool_says_what_it_retired_and_reports_a_bad_id_as_an_error(store):
    content, is_error = tools.run(Settings(), "remember", {"fact": "Sam's terminal is WezTerm.", "replaces": OLD})
    assert not is_error and content.startswith("stored as memory:") and content.endswith(f"retired {OLD}, which it replaces")
    content, is_error = tools.run(Settings(), "remember", {"fact": "Sam drinks tea.", "replaces": "note:abc"})
    assert is_error and "memory id" in content


def test_learned_replacements_are_read_too():
    assert memory.replaced({"learned": {"replaces": OLD}}) == OLD
    assert memory.replaced({"learned": {"replaces": None}}) is None
    assert memory.replaced({}) is None

def test_identical_save_reuses_id_only_in_same_project(store, monkeypatch):
    first = memory.remember(Settings(), "Sam drinks tea.", ["project:work"])
    other = memory.remember(Settings(), "Sam drinks tea.", ["project:home"])
    assert first != other
    monkeypatch.setattr(embed, "embed_documents", lambda *args: pytest.fail("embedded a duplicate"))
    assert memory.remember(Settings(), " Sam drinks tea. ", ["project:work"]) == first


def test_card_correction_preserves_project_and_topic(store):
    first = memory.remember(Settings(), "Release in May", ["project:work", "launch", "confidence:inferred"])
    new = memory.remember(Settings(), "Release in June", ["confidence:confirmed"], replaces=first)
    assert memory.get(Settings(), new)["tags"] == ["confidence:confirmed", "launch", "memory", "project:work"]
    assert memory.get(Settings(), first)["retired"]["by"] == new


def test_a_correction_retires_identical_copies_in_the_same_place_only(store):
    chunks, retired = store
    words = "Sam's terminal is Alacritty."
    for source, tags in [("memory:00000000000a", ["memory", "learned"]),          # the same words again
                         ("memory:00000000000b", ["memory", "project:work"]),     # another project
                         ("memory:00000000000c", ["memory", "room", "room:team"]),  # a room
                         ("note:abc", ["memory"])]:                               # not a memory id
        chunks.insert_one({"source": source, "chunk_index": 0, "text": words, "tags": tags})
    assert memory.duplicates(Settings(), OLD) == ["memory:00000000000a"]
    content, is_error = tools.run(Settings(), "remember", {"fact": words, "replaces": OLD, "tags": ["confidence:confirmed"]})
    assert not is_error and content.endswith(f"retired {OLD}, which it replaces, and 1 identical copy of it")
    new = content.split()[2].rstrip(";")
    assert sources(retired) == {OLD, "memory:00000000000a"} and all(d["retired"]["by"] == new for d in retired.docs)
    assert sources(chunks) == {new, "memory:00000000000b", "memory:00000000000c", "note:abc"}   # the same words saved anew stay
    assert memory.restore(Settings(), "memory:00000000000a") == 1


def test_forgetting_removes_identical_copies_in_the_same_place_only(store):
    chunks, _ = store
    words = "Sam's terminal is Alacritty."
    for source, tags in [("memory:00000000000a", ["memory"]),                     # the same words again
                         ("memory:00000000000b", ["memory", "project:work"]),     # another project
                         ("memory:00000000000c", ["memory", "room", "room:team"])]:  # a room
        chunks.insert_one({"source": source, "chunk_index": 0, "text": words, "tags": tags})
    assert tools.run(Settings(), "forget", {"source": OLD}) == ("removed 2 memories", False)
    assert sources(chunks) == {"memory:00000000000b", "memory:00000000000c"}
    assert tools.run(Settings(), "forget", {"source": "memory:00000000000b"}) == ("removed 1 memory", False)


def test_stack_inbox_is_private_and_reviews_are_reversible(store, monkeypatch):
    from recall import stack, stale

    chunks, retired = store

    class Decisions:
        ids = set()

        def find_one(self, query):
            return {"ids": self.ids}

        def update_one(self, query, update, upsert):
            if "$pull" in update:
                self.ids.remove(update["$pull"]["ids"])
            else:
                self.ids.add(update["$addToSet"]["ids"])

    decisions = Decisions()
    monkeypatch.setattr(db, "state", lambda _: decisions)
    names = [{"old": "Alacritty", "new": "Ghostty", "auto": False}]
    monkeypatch.setattr(stack, "old_names", lambda _: names)
    for i, tag in enumerate(["vault", "room", "room:private", "recall-check"]):
        chunks.insert_one({"source": f"memory:{i:012x}", "tags": ["memory", tag], "text": "Uses Alacritty."})
    s = Settings()
    item, = stale.conflicts(s)
    assert item["source"] == OLD and not item["dismissed"]
    stale.resolve_conflict(s, item["id"], "dismiss", None)
    assert stale.conflicts(s)[0]["dismissed"] and OLD in sources(chunks)
    names[0]["new"] = "Rio"
    assert not stale.conflicts(s)[0]["dismissed"]
    with pytest.raises(stack.Conflict):
        stale.resolve_conflict(s, item["id"], "historical", None)
    names[0]["new"] = "Ghostty"
    stale.resolve_conflict(s, item["id"], "reopen", None)
    stale.resolve_conflict(s, item["id"], "historical", None)
    assert not stale.conflicts(s) and OLD in sources(retired)
    memory.restore(s, OLD)
    stale.resolve_conflict(s, item["id"], "correct", "Sam's terminal is Ghostty.")
    assert not stale.conflicts(s) and OLD in sources(retired)
    assert any(d.get("replaces") == OLD for d in chunks.docs)
