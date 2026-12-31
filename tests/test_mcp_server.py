import re
from datetime import datetime, timezone

import pytest
from mcp import Client

from recall import mcp_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_run(settings, name, args):
        seen.append((name, args))
        if args.get("query") == "boom":
            return "database error: nope", True
        return f"ok {name}", False

    monkeypatch.setattr(mcp_server, "_settings", lambda: "SETTINGS")
    monkeypatch.setattr(mcp_server.agent_tools, "run", fake_run)
    return seen


@pytest.mark.anyio
async def test_tool_list_and_hints():
    async with Client(mcp_server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "profile", "catch_up", "search", "remember", "forget", "feedback", "list_memories", "list_categories", "set_category", "confirm_memory", "create_room", "list_rooms", "invite_to_room", "join_room", "leave_room",
        "room_members", "remove_from_room", "list_sources", "save_url_or_file",
        "save_note", "recent_events", "metrics_summary", "metrics_manual", "record_metric",
        "open_items", "close_open_item", "reopen_open_item",
    }
    assert tools["search"].annotations.read_only_hint is True
    assert tools["open_items"].annotations.read_only_hint is True
    assert tools["close_open_item"].annotations.destructive_hint is False
    assert tools["forget"].annotations.destructive_hint is True
    assert not any("vault" in name for name in tools)


@pytest.mark.anyio
async def test_search_passes_through_and_drops_nones(calls):
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        result = await client.call_tool("search", {"query": "niri", "include_events": True})
    assert result.content[0].text == "ok search_knowledge"
    assert calls == [("search_knowledge", {"query": "niri", "limit": 5, "include_events": True, "max_chars": 700})]


@pytest.mark.anyio
async def test_search_full_drops_the_excerpt_cap(calls):
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        await client.call_tool("search", {"query": "niri", "full": True, "limit": 2})
    assert calls == [("search_knowledge", {"query": "niri", "limit": 2, "include_events": False})]


@pytest.mark.anyio
async def test_agent_error_becomes_tool_error(calls):
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("search", {"query": "boom"})
    assert result.is_error and "database error" in result.content[0].text


@pytest.mark.anyio
async def test_since_is_validated(calls):
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("recent_events", {"since": "yesterday"})
    assert result.is_error


def _note(title, detail, hour, minute=0):
    summary = title.split(": ", 1)[1]
    return {"title": title, "text": f"[ts] desktop-notification / x\n{summary}\n{detail}",
            "created_at": datetime(2026, 11, 10, hour, minute, tzinfo=timezone.utc),
            "event": {"source": "desktop-notification"}}


def test_format_events_groups_repeated_titles():
    rows = [  # newest first, as the query returns them
        _note("Claude: PC health check", "all good", 12, 30),
        {"title": "discord: hi", "text": "[ts] hermes / discord\nUser: hi\nHermes: hello",
         "created_at": datetime(2026, 11, 10, 12, tzinfo=timezone.utc), "event": {"source": "hermes"}},
        _note("Claude: PC health check", "checking disks", 11, 45),
        _note("Claude: PC health check", "started", 11, 0),
        _note("Tether: Anthropic", "usage report", 10),
    ]
    text = mcp_server.format_events(rows, 10)
    lines = text.splitlines()
    assert sum("PC health check" in l for l in lines) == 1
    assert "x3" in lines[0] and "latest: all good" in lines[0] and "checking disks" not in text
    assert "discord: hi" in lines[1] and "User: hi / Hermes: hello" in lines[2]
    assert "Tether: Anthropic" in lines[3] and "x" not in lines[3].split("Anthropic")[1].split("(")[0]


def test_format_events_limit_reports_what_is_hidden():
    rows = [_note(f"App: n{i}", "", 12, 59 - i) for i in range(5)]
    text = mcp_server.format_events(rows, 2)
    assert "n0" in text and "n1" in text and "n2" not in text
    assert "3 older line(s) not shown" in text


@pytest.mark.anyio
async def test_recent_events_tool(monkeypatch, calls):
    monkeypatch.setattr(mcp_server.ingest, "recent_events", lambda s, since, source, limit: [_note("Claude: Done", "ok", 9)])
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        text = (await client.call_tool("recent_events", {})).content[0].text
    assert "Claude: Done" in text and "(ok)" in text


@pytest.mark.anyio
async def test_unconfigured_reports_cleanly(monkeypatch):
    mcp_server._settings.cache_clear()
    monkeypatch.setattr(mcp_server.config, "load", lambda: (_ for _ in ()).throw(SystemExit("MONGODB_URI is not set.")))
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("list_sources", {})
    assert result.is_error and "not configured" in result.content[0].text
    mcp_server._settings.cache_clear()


@pytest.mark.anyio
async def test_open_items_are_listed_with_ids_and_closed_only_by_a_real_id(monkeypatch):
    from recall import openitems, serve

    notes = [{"source": "session:a", "title": "Older work", "date": "2026-11-08T12:00:00+00:00", "folder": "~/x", "kind": "claude",
              "items": ["Sign in on the phone.", "Nothing is pushed."], "ids": ["open:ba9876543210", "open:0123456789ab"],
              "kinds": ["step", "other"]}]
    asked = []
    monkeypatch.setattr(mcp_server, "_settings", lambda: None)
    monkeypatch.setattr(serve, "open_items", lambda settings, req: asked.append(req) or {"ok": True, "days": req["days"], "notes": notes if req["days"] > 1 else []})
    closed = []

    def close(settings, item, how, why, by):
        if item != "open:0123456789ab":
            raise LookupError(f"no session note of the last 90 days lists {item}")
        closed.append((item, how, why, by))
        return openitems.Item(item, "Nothing is pushed.", "session:a", "Older work", None)

    monkeypatch.setattr(openitems, "close_by_hand", close)
    async with Client(mcp_server.mcp) as client:
        listing = (await client.call_tool("open_items", {})).content[0].text
        assert listing.startswith("2 open item(s) from 1 session(s) in the last 14 days")
        assert "2026-11-08  Older work  (~/x; session:a)" in listing
        assert "- (yours) Sign in on the phone.  [open:ba9876543210]\n- (unsorted) Nothing is pushed.  [open:0123456789ab]" in listing
        await client.call_tool("open_items", {"days": 3, "kind": "step", "everything": True})
        assert asked[0]["kinds"] is None and asked[0]["all"] is False and asked[0]["limit"] == 100
        assert (asked[1]["kinds"], asked[1]["all"], asked[1]["days"]) == (["step"], True, 3)
        assert (await client.call_tool("open_items", {"days": 1})).content[0].text == "nothing is open from the last 1 days"

        done = await client.call_tool("close_open_item", {"item": "open:0123456789ab", "why": "They pushed it this morning."})
        assert done.content[0].text == "closed (done): Nothing is pushed."
        assert closed == [("open:0123456789ab", "done", "They pushed it this morning.", "assistant")]
        missing = await client.call_tool("close_open_item", {"item": "open:ffffffffffff", "how": "dropped"})
        assert missing.is_error and "no session note" in missing.content[0].text
        bad = await client.call_tool("reopen_open_item", {"item": "memory:0123456789ab"})
        assert bad.is_error and "open:0123456789ab" in bad.content[0].text


@pytest.mark.anyio
async def test_remember_passes_replaces_through(calls):
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        await client.call_tool("remember", {"fact": "Sam uses WezTerm."})
        await client.call_tool("remember", {"fact": "Sam uses Ghostty.", "replaces": "memory:0123456789ab"})
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert calls == [("remember", {"fact": "Sam uses WezTerm."}),
                     ("remember", {"fact": "Sam uses Ghostty.", "replaces": "memory:0123456789ab"})]
    assert "replaces" in tools["remember"].input_schema["properties"]


# ----- prompts and resources ------------------------------------------------------

@pytest.mark.anyio
async def test_prompts_and_resources_are_listed():
    async with Client(mcp_server.mcp) as client:
        prompts = {p.name for p in (await client.list_prompts()).prompts}
        static = {str(r.uri) for r in (await client.list_resources()).resources}
        templates = {t.uri_template for t in (await client.list_resource_templates()).resource_templates}
    assert prompts == {"setup_memory", "catch_up", "what_do_you_know"}
    assert static == {"recall://profile"} and templates == {"memory://{id}"}


@pytest.mark.anyio
@pytest.mark.parametrize("host, where", [
    ("claude-code", "CLAUDE.md"), ("claude-ai", "personal preferences"), ("cursor", ".cursor/rules/recall.mdc"),
    ("codex", "AGENTS.md"),
])
async def test_setup_memory_says_where_the_rules_go(host, where):
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        text = (await client.get_prompt("setup_memory", {"host": host})).messages[0].content.text
    assert where in text and mcp_server.RULES in text
    assert ("contrib/claude-hook/" in text) == (host in ("claude-code", "codex"))


def test_the_rules_name_only_tools_that_exist_and_teach_replaces():
    named = set(re.findall(r"`(\w+)`", mcp_server.RULES)) - {"replaces"}
    assert named <= {fn.__name__ for fn, _, _ in mcp_server.TOOLS}
    assert "`replaces`" in mcp_server.RULES


@pytest.mark.anyio
async def test_catch_up_and_what_do_you_know_bring_the_material_along(calls, monkeypatch):
    monkeypatch.setattr("recall.serve.catch_up", lambda settings, days, with_profile: f"NOTES {days}")
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        caught = (await client.get_prompt("catch_up", {"days": "3"})).messages[0].content.text
        known = (await client.get_prompt("what_do_you_know", {"topic": "niri"})).messages[0].content.text
    assert caught.endswith("NOTES 3") and "still open" in caught
    assert '"niri"' in known and known.endswith("ok search_knowledge")
    assert calls == [("search_knowledge", {"query": "niri", "limit": 8, "max_chars": 700})]


WHEN = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def memories(monkeypatch):
    rows = {
        "memory:0123456789ab": {"source": "memory:0123456789ab", "text": "Sam uses WezTerm.", "created_at": WHEN,
                                "tags": ["memory", "setup"], "replaces": "memory:aaaaaaaaaaaa"},
        "memory:aaaaaaaaaaaa": {"source": "memory:aaaaaaaaaaaa", "text": "Sam uses Alacritty.", "created_at": WHEN,
                                "tags": ["memory"], "retired": {"at": WHEN, "why": "replaced by a newer fact",
                                                                "by": "memory:0123456789ab"}},
    }
    monkeypatch.setattr(mcp_server, "_settings", lambda: "SETTINGS")
    monkeypatch.setattr("recall.agent.memory.get", lambda settings, source: rows.get(source))


@pytest.mark.anyio
async def test_a_memory_resource_shows_the_fact_and_what_replaced_what(memories):
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        live = (await client.read_resource("memory://0123456789ab")).contents[0].text
        old = (await client.read_resource("memory://aaaaaaaaaaaa")).contents[0].text
    assert live.startswith("memory:0123456789ab  stored 2026-12-01  tags: setup") and "Sam uses WezTerm." in live
    assert "It replaced memory:aaaaaaaaaaaa." in live and "Retired" not in live
    assert "Retired 2026-12-01: replaced by a newer fact, replaced by memory:0123456789ab" in old
    assert "--restore memory:aaaaaaaaaaaa" in old


@pytest.mark.anyio
@pytest.mark.parametrize("uri", ["memory://ffffffffffff", "memory://not-an-id"])
async def test_an_unknown_or_malformed_memory_is_an_error(memories, uri):
    async with Client(mcp_server.mcp) as client:
        with pytest.raises(Exception):
            await client.read_resource(uri)



@pytest.mark.anyio
async def test_feedback_records_who_and_reports_a_bad_source(monkeypatch):
    from recall import feedback as feedback_mod

    seen = []

    def record(settings, source, helpful, query=None, why=None, by=None):
        if source == "nope":
            raise ValueError("nope is not stored")
        seen.append((source, helpful, query, why, by))
        return feedback_mod.Score(source, -0.2, 1, WHEN)

    monkeypatch.setattr(mcp_server, "_settings", lambda: "SETTINGS")
    monkeypatch.setattr(feedback_mod, "record", record)
    async with Client(mcp_server.mcp) as client:
        ok = await client.call_tool("feedback", {"source": "note:abc", "helpful": False, "why": "moved in October"})
        bad = await client.call_tool("feedback", {"source": "nope", "helpful": True})
    assert ok.content[0].text == "noted; note:abc now leans misleading (-0.20 after 1 judgement)"
    assert bad.is_error and "not stored" in bad.content[0].text
    assert seen == [("note:abc", False, None, "moved in October", "local")]


@pytest.mark.anyio
async def test_search_results_end_with_the_feedback_hint_only_when_there_are_hits(monkeypatch):
    answers = {"niri": "### niri\nsource: note:abc #0\ntext", "nothing": "no results"}
    monkeypatch.setattr(mcp_server, "_settings", lambda: "SETTINGS")
    monkeypatch.setattr(mcp_server.agent_tools, "run", lambda settings, name, args: (answers[args["query"]], False))
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        found = (await client.call_tool("search", {"query": "niri"})).content[0].text
        empty = (await client.call_tool("search", {"query": "nothing"})).content[0].text
    assert found.endswith(mcp_server.FEEDBACK_HINT) and empty == "no results"
