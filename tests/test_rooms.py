"""Rooms: memories kept apart from the owner's own, shared by naming the room."""

import pytest

from recall import db, embed, rooms, search
from recall.agent import memory, tools

OWN = "memory:0123456789ab"


class Cursor(list):
    def sort(self, key, direction=1):
        return Cursor(sorted(self, key=lambda d: d.get(key) or 0, reverse=direction < 0))

    def limit(self, n):
        return Cursor(self[:n])


class Collection:
    """Enough of a pymongo collection for rooms and memories: tags with $all/$nin, equality elsewhere."""

    def __init__(self, docs=()):
        self.docs = [dict(d) for d in docs]

    @staticmethod
    def _match(doc, query):
        for key, want in query.items():
            have = doc.get(key)
            if key == "tags":
                tags = have or []
                if isinstance(want, dict):
                    if not all(t in tags for t in want.get("$all", [])):
                        return False
                    if any(t in tags for t in want.get("$nin", [])):
                        return False
                elif want not in tags:
                    return False
            elif have != want:
                return False
        return True

    def find(self, query, projection=None):
        return Cursor(dict(d) for d in self.docs if self._match(d, query))

    def find_one(self, query, projection=None):
        found = self.find(query)
        return found[0] if found else None

    def count_documents(self, query):
        return len(self.find(query))

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def insert_many(self, docs):
        self.docs.extend(dict(d) for d in docs)

    def delete_many(self, query):
        keep = [d for d in self.docs if not self._match(d, query)]
        self.docs = keep


class Settings:
    doc_model = "voyage-test"


@pytest.fixture
def store(monkeypatch):
    chunks = Collection([{"source": OWN, "chunk_index": 0, "text": "Sam uses WezTerm.", "tags": ["memory"],
                          "created_at": 1}])
    made, retired = Collection(), Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: chunks)
    monkeypatch.setattr(db, "rooms", lambda settings: made)
    monkeypatch.setattr(db, "retired", lambda settings: retired)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: [[0.0] * 4 for _ in texts])
    rooms.create(Settings(), "claude", "what Claude sessions share", by="U-me")
    return chunks, made


def test_a_room_is_made_once_and_names_are_checked(store):
    _, made = store
    assert rooms.create(Settings(), "claude") is False and len(made.docs) == 1
    assert made.docs[0]["purpose"] == "what Claude sessions share" and made.docs[0]["created_by"] == "U-me"
    for bad in ("", "Has Space", "-dash", "x" * 33, "room:claude"):
        with pytest.raises(ValueError, match="lowercase"):
            rooms.create(Settings(), bad)
    assert rooms.check_name(" Claude ") == "claude"


def test_a_memory_in_a_room_carries_its_tags_and_an_unknown_room_is_refused(store):
    chunks, _ = store
    source = memory.remember(Settings(), "The recall repo deploys with deploy.sh.", room="claude")
    doc = next(d for d in chunks.docs if d["source"] == source)
    assert doc["tags"] == ["memory", "room", "room:claude"] and rooms.room_of(doc["tags"]) == "claude"
    with pytest.raises(ValueError, match="no room 'work'"):
        memory.remember(Settings(), "Something.", room="work")
    assert len(chunks.docs) == 2


def test_the_owners_list_leaves_rooms_out_and_a_room_lists_only_its_own(store):
    source = memory.remember(Settings(), "The recall repo deploys with deploy.sh.", room="claude")
    assert [r["source"] for r in memory.recent(Settings())] == [OWN]
    assert [r["source"] for r in memory.recent(Settings(), room="claude")] == [source]


def test_a_memory_replaces_only_one_in_the_same_place(store):
    chunks, _ = store
    in_room = memory.remember(Settings(), "Deploys use deploy.sh.", room="claude")
    with pytest.raises(ValueError, match="same place"):
        memory.remember(Settings(), "Sam uses Ghostty.", room="claude", replaces=OWN)
    with pytest.raises(ValueError, match="same place"):
        memory.remember(Settings(), "Deploys use wrangler.", replaces=in_room)
    newer = memory.remember(Settings(), "Deploys use wrangler.", room="claude", replaces=in_room)
    assert {d["source"] for d in chunks.docs} == {OWN, newer}


def test_listing_counts_each_rooms_memories(store):
    memory.remember(Settings(), "Deploys use deploy.sh.", room="claude")
    rooms.create(Settings(), "work")
    assert [(r["name"], r["memories"]) for r in rooms.listing(Settings())] == [("claude", 1), ("work", 0)]


def test_tools_search_a_room_alone_and_say_where_a_fact_went(store, monkeypatch):
    seen = {}
    monkeypatch.setattr(search, "search", lambda settings, query, **kw: seen.update(kw) or search.Results())
    tools.run(Settings(), "search_knowledge", {"query": "deploy", "room": "claude", "tags": ["setup"]})
    assert seen["tags"] == ["room:claude"]
    content, is_error = tools.run(Settings(), "search_knowledge", {"query": "deploy", "room": "nope"})
    assert is_error and "no room 'nope'" in content
    content, is_error = tools.run(Settings(), "remember", {"fact": "Deploys use deploy.sh.", "room": "claude"})
    assert not is_error and content.endswith("in room 'claude'")
    content, _ = tools.run(Settings(), "list_memories", {"room": "claude"})
    assert "Deploys use deploy.sh." in content and "WezTerm" not in content


def test_search_leaves_rooms_out_unless_one_is_asked_for():
    assert "room" in search._excluded(None, False) and "room" in search._excluded(["setup"], False)
    assert "room" not in search._excluded(["room:claude"], False)
