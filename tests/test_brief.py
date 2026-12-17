from datetime import datetime, timezone

import pytest
from mcp import Client, types
from mcp.shared.exceptions import MCPError
from mcp.server.auth.provider import AccessToken

from recall import brief, mcp_server, online, serve
from recall.agent import memory

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def note(i, project="recall"):
    return {"source": f"session:{i}", "title": f"Session: Work {i}", "tags": ["session-note"],
            "text": "## Decisions\n- Use blue\n## Still open\n- Check sizing\n- Ask about icons\n- Verify layout",
            "session": {"cwd": f"/home/user/Projects/{project}/.claude/worktrees/branch"},
            "created_at": NOW}


class Store:
    def closed(self, ids):
        return set()

    def kinds(self, sources):
        return {}


def test_project_isolation_budget_and_full_mode():
    rows = [note(i) for i in range(84)] + [note(84, "other"), dict(note(85), tags=["vault"])]
    def run(**kw):
        return serve.catch_up(None, now=NOW, load=lambda *_: rows, store=Store(), with_profile=False, **kw)
    concise = run()
    assert "6 of 85" in concise and "session:84" in concise and "Use blue" in concise
    assert "session:85" not in concise and "Verify layout" not in concise and len(concise) < 5000
    assert "session:84" not in run(project="Recall")
    assert "session:84" in run(project="other") and "session:0" not in run(project="other")
    assert "Verify layout" in run(limit=None) and run(limit=None).count("session:") == 85
    assert "none" in run(project="missing")


def test_conflicts_and_copies_stay_in_one_project():
    def row(i, text, *tags):
        return {"text": text, "source": f"memory:{i:012x}", "tags": list(tags), "created_at": NOW}
    fact = "Sam's terminal is rio."
    other = "Sam's terminal is foot."
    rows = [row(1, fact, "confidence:confirmed"), row(2, fact), row(3, other, "learned"),
            row(4, other, "project:another"), row(5, fact, "room"), row(6, fact, "vault")]
    one, two, three = memory.review(rows)
    assert one["copies"] == [rows[1]["source"]]
    assert one["review"] == [two["id"]] and two["review"] == [one["id"]]
    assert three["review"] == []
    assert [c["confidence"] for c in (one, two, three)] == ["confirmed", "inferred", "unverified"]


def test_a_worktree_belongs_to_its_checkout_wherever_it_lives():
    assert brief.folder_project("~/dev/recall/.claude/worktrees/fix-1") == "recall"
    assert brief.folder_project("/home/user/Projects/recall/.claude/worktrees/fix-1") == "recall"
    assert brief.folder_project("~/dev/recall") == "recall" and brief.folder_project("~") == ""


@pytest.fixture
def server(monkeypatch):
    access = AccessToken(token="token", subject="me", client_id="test", scopes=online.SCOPES)
    monkeypatch.setattr(online, "get_access_token", lambda: access)
    monkeypatch.setattr(mcp_server, "_settings", lambda: None)
    return online.build(online.load_settings({"RECALL_ONLINE_URL": "https://example.org/mcp",
        "RECALL_ONLINE_ISSUER": "https://auth.example.org", "RECALL_ONLINE_SUBJECTS": "me"}))


@pytest.mark.anyio
async def test_dashboard_resource_and_private_payload(server, monkeypatch):
    monkeypatch.setattr(serve, "_note_chunks", lambda *_: [note(1)])
    monkeypatch.setattr(serve.openitems, "Store", lambda _: Store())
    monkeypatch.setattr(memory, "recent", lambda *a, **kw: [{"text": "private example", "source": "memory:0123456789ab",
                                                              "tags": ["memory"], "created_at": NOW}])
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        uri = tools["show_dashboard"].meta["ui"]["resourceUri"]
        html = (await client.read_resource(uri)).contents[0]
        assert html.mime_type == "text/html;profile=mcp-app" and "ui/initialize" in html.text
        result = await client.call_tool("show_dashboard", {})
        assert not result.is_error, result.content
        assert result.structured_content["counts"] == [3, 1, 1]
        assert result.meta["dashboard"]["memories"][0]["text"] == "private example"
        assert "private example" not in str(result.content) + str(result.structured_content) + html.text
        assert (await client.call_tool("show_dashboard", {"project": "../x"})).is_error


@pytest.mark.anyio
async def test_vault_requires_real_client_approval(server, monkeypatch):
    calls, prompts = [], []
    monkeypatch.setattr(mcp_server.vault, "list_entries", lambda _: calls.append(1) or [])
    async def prompt(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"approve": len(prompts) == 2})
    async with Client(server, elicitation_callback=prompt) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        for name in ("vault_list", "vault_get", "vault_save"):
            assert "approval" not in tools[name].input_schema["properties"]
        denied = await client.call_tool("vault_list", {})
        assert denied.is_error and not calls
        approved = await client.call_tool("vault_list", {})
        assert not approved.is_error, approved.content
        assert calls == [1] and len(prompts) == 2
    async with Client(server) as client:
        with pytest.raises(MCPError, match="elicitation"):
            await client.call_tool("vault_list", {"approval": {"approve": True}})
        assert calls == [1]


@pytest.mark.anyio
async def test_project_round_trip_and_room_boundary(server, monkeypatch):
    seen = []
    monkeypatch.setattr(mcp_server.agent_tools, "run", lambda _, name, args: (seen.append(args) or "ok", False))
    async with Client(server) as client:
        for name, params in [("remember", {"fact": "Use blue", "confidence": "confirmed"}),
                             ("list_memories", {}), ("search", {"query": "palette"})]:
            assert not (await client.call_tool(name, {**params, "project": "Luna"})).is_error
            assert (await client.call_tool(name, {**params, "project": "luna", "room": "team"})).is_error
    assert seen[0]["tags"] == ["project:luna", "confidence:confirmed"]
    assert seen[1]["tag"] == "project:luna"
    assert seen[2]["tags"] == ["project:luna"]


@pytest.mark.anyio
async def test_rejected_save_and_open_never_touch_vault(server, monkeypatch):
    prompts = []
    async def decline(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="decline")
    monkeypatch.setattr(mcp_server.vault, "store", lambda *a, **k: pytest.fail("saved"))
    monkeypatch.setattr(mcp_server, "_vault_entry", lambda *a: pytest.fail("opened"))
    async with Client(server, elicitation_callback=decline) as client:
        assert (await client.call_tool("vault_save", {"title": "sample", "text": "dummy content"})).is_error
        assert (await client.call_tool("vault_get", {"query": "sample"})).is_error
    assert len(prompts) == 2 and all("sample" in p and "dummy content" not in p for p in prompts)


@pytest.mark.anyio
async def test_a_blank_vault_request_is_refused_before_any_prompt(server, monkeypatch):
    prompts = []
    async def prompt(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"approve": True})
    monkeypatch.setattr(mcp_server.vault, "store", lambda *a, **k: pytest.fail("saved"))
    monkeypatch.setattr(mcp_server, "_vault_entry", lambda *a: pytest.fail("opened"))
    async with Client(server, elicitation_callback=prompt) as client:
        assert (await client.call_tool("vault_get", {"query": "  "})).is_error
        assert (await client.call_tool("vault_save", {"title": " ", "text": "dummy content"})).is_error
        assert (await client.call_tool("vault_save", {"title": "sample", "text": " "})).is_error
    assert prompts == []
