from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from recall import chunk, condense, db, doctor, embed

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
SOURCE = "file:/home/you/.claude/projects/-home-you/memory/project-hermes-agent.md"
SETTINGS = SimpleNamespace(doc_model="voyage-4")


class Coll:
    """Just enough of a pymongo collection: exact-match finds on top-level fields."""

    def __init__(self):
        self.docs: list[dict] = []
        self._next = 0

    @staticmethod
    def _match(doc, query):
        return all(doc.get(k) == v for k, v in query.items())

    def find(self, query, fields=None):
        out = [dict(d) for d in self.docs if self._match(d, query)]
        if fields and fields.get("embedding") == 0:
            for d in out:
                d.pop("embedding", None)
        return out

    def find_one(self, query, fields=None):
        found = self.find(query, fields)
        return found[0] if found else None

    def insert_many(self, docs):
        for d in docs:
            self._next += 1
            self.docs.append({"_id": self._next, **d} if "_id" not in d else dict(d))

    def delete_many(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._match(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))


@pytest.fixture
def store(monkeypatch):
    chunks, originals = Coll(), Coll()
    monkeypatch.setattr(db, "chunks", lambda _s: chunks)
    monkeypatch.setattr(db, "originals", lambda _s: originals)
    monkeypatch.setattr(embed, "embed_documents", lambda _s, pieces: [[0.0] for _ in pieces])
    monkeypatch.delenv("RECALL_NOTE_MAX_KB", raising=False)
    return chunks, originals


def long_note(n: int = 40) -> str:
    return "\n\n".join(f"## Step {i}\nOn day {i} the gateway was restarted and port {9000 + i} was tried. " * 3
                       for i in range(n))


def save(chunks: Coll, source: str, text: str, tags: list[str], **extra) -> None:
    chunks.insert_many([{"source": source, "title": "Claude memory: project-hermes-agent.md", "chunk_index": i,
                         "text": piece, "embedding": [1.0], "tags": tags, **extra}
                        for i, piece in enumerate(chunk.split(text))])


def test_rejoin_undoes_the_overlap_of_split():
    for text in (long_note(), "one paragraph " * 400, "short", "a\n\nb\n\n" + "x" * 4000 + "\n\nc"):
        normal = "\n\n".join(p.strip() for p in text.strip().split("\n\n") if p.strip())
        assert condense.rejoin(chunk.split(text)) == normal


def test_only_notes_kept_by_assistants_count():
    rows = [{"_id": SOURCE, "title": "hermes", "tags": ["claude", "memory-note"], "chunks": 72, "chars": 94_000},
            {"_id": "file:/home/you/Projects/recall/README.md", "tags": ["recall"], "chunks": 49, "chars": 60_000},
            {"_id": "note:abc", "tags": [], "chunks": 2, "chars": 2_500},
            {"_id": "session:x", "tags": ["session-note"], "chunks": 1, "chars": 900}]
    sized = condense.sizes(rows)
    assert [s.source for s in sized] == [SOURCE, "note:abc", "session:x"]
    assert sized[0].chars == 94_000 - 71 * chunk.OVERLAP and sized[0].kb == 80
    assert sized[1].chars == 2_300


def test_size_limit_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("RECALL_NOTE_MAX_KB", raising=False)
    assert condense.max_kb() == 40
    monkeypatch.setenv("RECALL_NOTE_MAX_KB", "0")
    assert condense.max_kb() == 0
    monkeypatch.setenv("RECALL_NOTE_MAX_KB", "lots")
    assert condense.max_kb() == 40
    assert condense.target_chars(78_000, 40) == 20_000
    assert condense.target_chars(30_000, 40) == 10_000
    assert condense.target_chars(6_000, 40) == condense.MIN_TARGET


def test_doctor_warns_about_oversized_notes_and_never_alerts(monkeypatch):
    big = [condense.Sized(SOURCE, "Claude memory: project-hermes-agent.md", 72, 78_000)]
    monkeypatch.setattr(condense, "oversized", lambda _s, _limit: big)
    check = doctor.check_note_sizes(SETTINGS)
    assert check.warn and not check.failed
    assert "project-hermes-agent.md (78 KB)" in check.detail and f"recall condense {SOURCE}" in check.detail
    big.append(condense.Sized("note:abc", "a note", 50, 50_000))
    assert "`recall condense --list`" in doctor.check_note_sizes(SETTINGS).detail
    monkeypatch.setattr(condense, "oversized", lambda _s, _limit: [])
    assert doctor.check_note_sizes(SETTINGS).ok
    monkeypatch.setenv("RECALL_NOTE_MAX_KB", "0")
    assert doctor.check_note_sizes(SETTINGS) is None


def test_condense_keeps_the_original_and_restore_brings_it_back(store):
    chunks, originals = store
    text = long_note()
    save(chunks, SOURCE, text, ["claude", "memory-note"], sync={"hash": "h1", "root": "/r"})
    before = [(d["chunk_index"], d["text"]) for d in chunks.docs]
    seen = {}

    def ask(system, prompt, schema):
        seen.update(system=system, prompt=prompt)
        return "## Gateway\nRuns on port 9039 since day 39."

    done = condense.condense(SETTINGS, SOURCE, ask, "claude-test", now=NOW)
    assert (done.before, done.after, done.chunks) == (len(condense.rejoin([t for _, t in before])), 42, 1)
    assert "Step 39" in seen["prompt"] and "at most" in seen["system"]
    [new] = chunks.find({"source": SOURCE})
    assert new["text"].startswith("## Gateway") and "condensed" in new["tags"]
    assert new["sync"] == {"hash": "h1", "root": "/r"}          # sync leaves it until the file changes
    assert new["condensed"] == {"at": NOW, "from_chars": done.before, "model": "claude-test"}
    assert sorted((d["chunk_index"], d["text"]) for d in originals.docs) == before
    assert all(d["kept"]["chars"] == done.before for d in originals.docs)

    # A second condense keeps the first original, not the condensed text.
    with pytest.raises(ValueError, match="hardly shorter"):
        condense.condense(SETTINGS, SOURCE, lambda *a: "## Gateway\nRuns on port 9039 since day 39!", "m", now=NOW)
    assert sorted((d["chunk_index"], d["text"]) for d in originals.docs) == before

    assert condense.restore(SETTINGS, SOURCE) == len(before)
    assert sorted((d["chunk_index"], d["text"]) for d in chunks.find({"source": SOURCE})) == before
    assert all("kept" not in d and "condensed" not in d for d in chunks.docs) and not originals.docs
    assert condense.restore(SETTINGS, SOURCE) == 0


def test_condensing_twice_keeps_the_first_original_unless_the_file_was_saved_again(store):
    chunks, originals = store
    save(chunks, SOURCE, long_note(), ["claude", "memory-note"])
    first = sorted(d["text"] for d in chunks.docs)
    condense.condense(SETTINGS, SOURCE, lambda *a: "x " * 3000, "m", now=NOW)
    condense.condense(SETTINGS, SOURCE, lambda *a: "y " * 500, "m", now=NOW)
    assert sorted(d["text"] for d in originals.docs) == first

    chunks.delete_many({"source": SOURCE})                      # sync saved the changed file whole
    save(chunks, SOURCE, long_note(45), ["claude", "memory-note"])
    newer = sorted(d["text"] for d in chunks.docs)
    condense.condense(SETTINGS, SOURCE, lambda *a: "z " * 500, "m", now=NOW)
    assert sorted(d["text"] for d in originals.docs) == newer


def test_condense_refuses_what_is_not_a_note_and_answers_that_will_not_do(store):
    chunks, originals = store
    with pytest.raises(LookupError):
        condense.condense(SETTINGS, "note:missing", lambda *a: "x", "m")
    save(chunks, "file:/home/you/Projects/recall/README.md", long_note(), ["recall"])
    with pytest.raises(ValueError, match="not a note"):
        condense.condense(SETTINGS, "file:/home/you/Projects/recall/README.md", lambda *a: "x", "m")
    save(chunks, "note:abc", long_note(), [])
    with pytest.raises(ValueError, match="nothing"):
        condense.condense(SETTINGS, "note:abc", lambda *a: "  ", "m")
    with pytest.raises(ValueError, match="secret"):
        condense.condense(SETTINGS, "note:abc", lambda *a: "key sk-ant-api03-abcdefghijklmnopqrstuv", "m")
    assert not originals.docs and all("condensed" not in d for d in chunks.docs)
