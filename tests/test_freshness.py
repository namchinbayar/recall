"""Freshness: when a memory was last confirmed, and the stale label on those nobody confirmed."""

from datetime import datetime, timedelta, timezone

import pytest

from recall import api, db, embed, freshness, search
from recall.agent import memory, tools

from test_categories import Collection, S

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def days_ago(n: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=n)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def chunks(monkeypatch):
    coll, retired = Collection(), Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: coll)
    monkeypatch.setattr(db, "retired", lambda settings: retired)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: [[0.0] for _ in texts])
    monkeypatch.delenv("RECALL_STALE_DAYS", raising=False)
    return coll


def test_a_memory_goes_stale_after_its_categorys_days():
    old = NOW - timedelta(days=200)
    assert freshness.stale(["memory", "category:stack"], old, now=NOW)            # 180 days
    assert not freshness.stale(["memory", "category:people"], old, now=NOW)       # a year
    assert not freshness.stale(["memory"], old, now=NOW)                          # no category: a year
    assert freshness.stale(["memory"], NOW - timedelta(days=400), now=NOW)
    assert not freshness.stale(["memory", "category:identity"], NOW - timedelta(days=4000), now=NOW)


def test_confirming_makes_it_fresh_again():
    old = NOW - timedelta(days=400)
    assert not freshness.stale(["memory", "category:stack"], old, NOW - timedelta(days=10), now=NOW)
    assert freshness.stale(["memory", "category:stack"], old, NOW - timedelta(days=181), now=NOW)


def test_only_memories_go_stale():
    old = NOW - timedelta(days=4000)
    assert not freshness.stale(["article"], old, now=NOW)
    assert not freshness.stale(["memory", "vault"], old, now=NOW)
    assert not freshness.stale(["memory"], None, now=NOW)


def test_one_number_of_days_for_everything_and_off(monkeypatch):
    old = NOW - timedelta(days=40)
    monkeypatch.setenv("RECALL_STALE_DAYS", "30")
    assert freshness.stale(["memory", "category:identity"], old, now=NOW)
    monkeypatch.setenv("RECALL_STALE_DAYS", "0")
    assert not freshness.stale(["memory", "category:stack"], NOW - timedelta(days=4000), now=NOW)
    monkeypatch.setenv("RECALL_STALE_DAYS", "soon")                                # not a number: the defaults
    assert not freshness.stale(["memory", "category:stack"], old, now=NOW)


def test_dates_without_a_zone_count_as_utc():
    assert freshness.stale(["memory"], datetime(2020, 1, 1), now=NOW)


def test_the_label_names_the_day():
    assert freshness.label(["memory"], NOW - timedelta(days=5), now=NOW) == ""
    assert "last confirmed 2025-01-01" in freshness.label(["memory"], datetime(2025, 1, 1, tzinfo=timezone.utc), now=NOW)


def test_verify_stamps_the_memory_and_its_copies(chunks):
    one = memory.remember(S, "The backups run at two.", created_at=days_ago(500))
    chunks.insert_one({**chunks.find_one({"source": one}), "source": "memory:" + "a" * 12})
    other = memory.remember(S, "The lamp is warm.", created_at=days_ago(500))
    at = freshness.verify(S, one)
    assert chunks.find_one({"source": one})["verified_at"] == at
    assert chunks.find_one({"source": "memory:" + "a" * 12})["verified_at"] == at
    assert "verified_at" not in chunks.find_one({"source": other})


def test_verify_refuses_what_is_not_a_stored_memory(chunks):
    with pytest.raises(ValueError, match="only a memory"):
        freshness.verify(S, "https://example.com/page")
    with pytest.raises(ValueError, match="not a stored memory"):
        freshness.verify(S, "memory:" + "0" * 12)


def test_saying_the_same_fact_again_confirms_it(chunks):
    one = memory.remember(S, "The backups run at two.")
    chunks.docs[0]["created_at"] = days_ago(500)
    assert memory.remember(S, "The backups run at two.") == one
    assert len(chunks.docs) == 1
    row = chunks.docs[0]
    assert not freshness.stale(row["tags"], row["created_at"], row["verified_at"])


def test_waiting_lists_the_stale_ones_longest_unconfirmed_first(chunks):
    fresh = memory.remember(S, "Fresh.", created_at=days_ago(3))
    old = memory.remember(S, "Old.", created_at=days_ago(400))
    older = memory.remember(S, "Older.", created_at=days_ago(900))
    checked = memory.remember(S, "Old but confirmed.", created_at=days_ago(900))
    freshness.verify(S, checked)
    chunks.insert_one({"source": "memory:" + "b" * 12, "text": "In a room.", "tags": ["memory", "room", "room:x"],
                       "created_at": days_ago(900)})
    found = [r["source"] for r in freshness.waiting(S)]
    assert found == [older, old]
    assert fresh not in found
    assert [r["source"] for r in freshness.waiting(S, limit=1)] == [older]


def test_list_memories_marks_the_stale_and_lists_only_them(chunks):
    memory.remember(S, "Fresh fact.", created_at=days_ago(3))
    old = memory.remember(S, "Old fact.", category="stack", created_at=days_ago(300))
    text, failed = tools.run(S, "list_memories", {})
    assert not failed
    by_line = {line.split()[0]: line for line in text.splitlines()}
    assert "stale" in by_line[old].split("]")[0]
    assert sum("stale" in line.split("]")[0] for line in text.splitlines()) == 1
    text, _ = tools.run(S, "list_memories", {"stale": True})
    assert text.splitlines() == [next(line for line in text.splitlines() if line.startswith(old))]
    assert "[stack]" in text and "last confirmed" in text
    freshness.verify(S, old)
    assert tools.run(S, "list_memories", {"stale": True})[0].startswith("nothing is stale")


def test_a_search_hit_says_when_a_memory_is_stale():
    def hit(**kw):
        return search.Hit(source="memory:" + "c" * 12, title="t", chunk_index=0, text="The backups run at two.",
                          score=0.9, tags=["memory", "category:stack"], **kw)

    assert "(stale: last confirmed" in tools._fmt_hits([hit(created_at=days_ago(300))])
    assert "stale" not in tools._fmt_hits([hit(created_at=days_ago(300), verified_at=days_ago(2))])
    assert "stale" not in tools._fmt_hits([hit(created_at=days_ago(3))])


def test_the_api_shows_stale_and_confirmed():
    row = {"source": "memory:" + "d" * 12, "text": "x", "tags": ["memory", "category:stack"], "created_at": days_ago(300)}
    assert api.memory_json(row)["stale"] is True
    seen = api.memory_json({**row, "verified_at": days_ago(1)})
    assert "stale" not in seen and seen["confirmed"]
    assert "stale" not in api.memory_json({**row, "retired": {"at": days_ago(1), "why": "replaced"}})


@pytest.mark.anyio
async def test_the_tools_confirm_and_list_stale(chunks, monkeypatch):
    from mcp import Client

    from recall import mcp_server

    monkeypatch.setattr(mcp_server, "_settings", lambda: S)
    old = memory.remember(S, "Old fact.", category="stack", created_at=days_ago(300))
    async with Client(mcp_server.mcp) as client:
        listed = await client.call_tool("list_memories", {"stale": True})
        assert listed.content[0].text.startswith(old)
        done = await client.call_tool("confirm_memory", {"source": old})
        assert done.content[0].text.startswith(f"{old} confirmed ")
        assert (await client.call_tool("list_memories", {"stale": True})).content[0].text.startswith("nothing is stale")
        narrowed = await client.call_tool("list_memories", {"stale": True, "category": "stack"})
        assert narrowed.is_error and "leave room" in narrowed.content[0].text
        missing = await client.call_tool("confirm_memory", {"source": "memory:" + "0" * 12})
        assert missing.is_error and "not a stored memory" in missing.content[0].text


def test_saying_it_again_also_confirms_copies_under_other_tags(chunks):
    one = memory.remember(S, "The backups run at two.", created_at=days_ago(500))
    chunks.insert_one({**chunks.find_one({"source": one}), "source": "memory:" + "e" * 12, "tags": ["backups", "memory"]})
    assert memory.remember(S, "The backups run at two.") == one
    assert freshness.waiting(S) == []
