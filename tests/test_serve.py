import importlib.util
import json
import re
import sys
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from recall import serve
from recall.search import Hit

PLUGIN = Path(__file__).parents[1] / "contrib" / "hermes-memory" / "recall" / "__init__.py"


def hit(title, text, score, tags=(), day=9, session=None):
    return Hit(source=f"x:{title}", title=title, chunk_index=0, text=text, score=score, tags=list(tags),
               created_at=datetime(2026, 11, day, 12, tzinfo=timezone.utc), session=session)


HITS = [
    hit("Session: syncd stopped", "syncd was failing in a loop and is now disabled. " * 30, 0.91, ["session-note"]),
    hit("Sam runs niri on CachyOS", "Sam runs niri on CachyOS.", 0.74, ["memory"], day=10),
    hit("Hermes MEMORY.md", "notes Hermes already has in its prompt", 0.70, ["hermes-memory"]),
    hit("Unrelated README", "something else entirely", 0.21, ["recall"]),
]


def find(settings, query, **kw):
    find.calls.append((query, kw))
    return list(HITS)


find.calls = []
PROFILE = "## How to work with him\n- Uses he/him. Prefers short answers."
KEPT: list[dict] = []


def test_context_keeps_relevant_hits_as_short_excerpts():
    out = serve.context(None, {"query": "  why did   syncd stop? ", "exclude_tags": ["hermes-memory"]}, find)
    assert out["ok"] and out["count"] == 2 and out["scores"] == [0.91, 0.74]
    first, second = out["text"].splitlines()
    assert first.startswith("- Session: syncd stopped, 2026-11-09: syncd was failing") and len(first) < 480
    assert second == "- memory, 2026-11-10: Sam runs niri on CachyOS."
    query, kw = find.calls[-1]
    assert query == "why did syncd stop?" and kw["pool"] == serve.POOL and kw["include_events"] is False
    assert kw["exclude_tags"] == ["hermes-memory"]          # filtered in the search, not only afterwards


def test_context_recalls_other_hermes_chats_but_not_the_asking_one():
    chats = lambda *a, **kw: [
        hit("local: Me: which terminal", "[2026-11-09 12:00 UTC] hermes / local\nMe: which terminal do I use?\nHermes: WezTerm.",
            0.9, ["event", "hermes"], session="this-chat"),
        hit("photon: Me: which terminal", "[2026-11-08 12:00 UTC] hermes / photon\nMe: which terminal again?\nHermes: WezTerm, since October.",
            0.8, ["event", "hermes"], day=8, session="older-chat"),
    ]
    out = serve.context(None, {"query": "which terminal", "include_events": True, "session_id": "this-chat"}, chats)
    assert out["count"] == 1
    assert out["text"] == "- earlier Hermes chat, 2026-11-08: Me: which terminal again? Hermes: WezTerm, since October."
    assert serve.context(None, {"query": "which terminal", "include_events": True}, chats)["count"] == 2


def test_context_honours_limits_and_bad_values():
    assert serve.context(None, {"query": "x", "min_score": 0.1}, find)["count"] == 4
    assert serve.context(None, {"query": "x", "min_score": 0.1, "limit": 1}, find)["count"] == 1
    assert serve.context(None, {"query": "x", "min_score": "high", "limit": "many", "max_chars": 5}, find)["count"] == 3
    nothing = {"ok": True, "count": 0, "text": "", "scores": [], "ids": [], "items": [], "queries": []}
    assert serve.context(None, {"query": "   "}, find) == nothing
    assert serve.context(None, {"query": "x", "min_score": 0.99}, find) == {**nothing, "queries": ["x"]}
    many = lambda *a, **kw: [hit("Same session (2026-11-09)", f"part {i}", 0.9 - i / 100, ["session-note"]) for i in range(5)]
    out = serve.context(None, {"query": "x"}, many)
    assert out["count"] == 2 and out["scores"] == [0.9, 0.89]                 # two excerpts per source at most
    assert out["text"].splitlines()[0] == "- Same session (2026-11-09): part 0"   # no second date


def test_context_gives_a_conversation_each_item_once():
    first = serve.context(None, {"query": "why did syncd stop?", "min_score": 0.1, "limit": 2}, find)
    assert first["ids"] == ["x:Session: syncd stopped#0", "x:Sam runs niri on CachyOS#0"]
    again = serve.context(None, {"query": "why did syncd stop?", "min_score": 0.1, "limit": 2, "seen": first["ids"]}, find)
    assert again["ids"] == ["x:Hermes MEMORY.md#0", "x:Unrelated README#0"]        # the next ones, not the same two
    everything = first["ids"] + again["ids"]
    assert serve.context(None, {"query": "why did syncd stop?", "min_score": 0.1, "seen": everything}, find)["count"] == 0


def test_context_leaves_out_sources_the_caller_already_has_at_hand():
    files = lambda *a, **kw: [
        Hit(source="file:/home/ada/Projects/app/README.md", title="README.md", chunk_index=3, text="How the sink starts.", score=0.9, tags=["app"]),
        Hit(source="file:/home/ada/Projects/app-old/NOTES.md", title="NOTES.md", chunk_index=0, text="The old sink.", score=0.8, tags=["app"]),
        hit("A memory about the sink", "The sink waits for DNS.", 0.7, ["memory"]),
    ]
    request = {"query": "how does the sink start after boot?", "exclude_sources": ["file:/home/ada/Projects/app/"]}
    out = serve.context(None, request, files)
    assert out["ids"] == ["file:/home/ada/Projects/app-old/NOTES.md#0", "x:A memory about the sink#0"]   # a prefix, not a lookalike
    assert serve.context(None, {**request, "exclude_sources": []}, files)["count"] == 3
    assert serve.context(None, {**request, "exclude_sources": "file:"}, files)["count"] == 3              # not a list: ignored
    assert serve.context(None, {**request, "exclude_sources": ["", 7, None]}, files)["count"] == 3


def test_context_can_use_a_later_chunk_after_the_top_chunks_were_seen():
    chunks = [Hit("notes", "Notes", i, f"Excerpt {i}", .95 - .01 * i, []) for i in range(9)]

    def ranked(settings, query, **kw):
        assert kw["pool"] == serve.POOL
        return serve.search.per_source(chunks, kw["cap"])[:kw["limit"]]

    req = {"query": "which excerpt is relevant here?", "limit": 1, "seen": [serve.hit_id(h) for h in chunks[:8]]}
    assert serve.context(None, req, ranked)["ids"] == ["notes#8"]


def test_context_reads_a_short_follow_up_with_the_message_before_it():
    serve.context(None, {"query": "and the other one?", "previous": "Which monitor is the main one on the desktop?"}, find)
    assert find.calls[-1][0] == "Which monitor is the main one on the desktop? and the other one?"
    long = "now tell me how the folder sync decides which files to skip and why"
    serve.context(None, {"query": long, "previous": "Which monitor is the main one on the desktop?"}, find)
    assert find.calls[-1][0] == long                                                # says enough by itself
    serve.context(None, {"query": "same again", "previous": "same again"}, find)
    assert find.calls[-1][0] == "same again"
    assert serve.context(None, {"query": "why did syncd stop?", "min_score": 0.72}, find)["scores"] == [0.91, 0.74]
    assert serve.context(None, {"query": "and why?", "min_score": 0.72}, find)["scores"] == [0.91]    # alone, a short one needs 0.82


def test_context_searches_a_project_message_with_the_projects_name():
    out = serve.context(None, {"query": "could the layout be simpler?", "folder": "~/Projects/recall"}, find)
    assert find.calls[-1][0] == "recall project: could the layout be simpler?" and out["queries"] == [find.calls[-1][0]]
    serve.context(None, {"query": "could the recall layout be simpler?", "folder": "~/Projects/recall"}, find)
    assert find.calls[-1][0] == "could the recall layout be simpler?"                  # it names the project already
    serve.context(None, {"query": "could the layout be simpler?", "folder": "~"}, find)
    assert find.calls[-1][0] == "could the layout be simpler?"                         # home is every project at once
    serve.context(None, {"query": "and the other one?", "previous": "Which monitor is the main one?", "folder": "~/Projects/recall"}, find)
    assert find.calls[-1][0] == "recall project: Which monitor is the main one? and the other one?"   # a follow-up stays one search


def test_context_gives_each_subject_of_a_message_its_best_hit():
    by_query = {
        "chime and backup": [hit("chime note", "the chime", 0.90), hit("chime session", "more chime", 0.85),
                             hit("chime again", "chime once more", 0.80), hit("chime four", "and again", 0.78)],
        "the chime": [hit("chime note", "the chime", 0.95)],
        "the backup": [hit("backup note", "restic runs nightly", 0.60), hit("weak", "something else", 0.30)],
    }
    asked = []

    def each(settings, query, **kw):
        asked.append(query)
        return list(by_query[query])

    out = serve.context(None, {"query": "the chime is back and the backup did not run", "limit": 3}, each,
                        searches=lambda *a: list(by_query))
    assert sorted(asked) == sorted(by_query) and out["queries"] == list(by_query)
    assert out["scores"] == [0.95, 0.85, 0.6]                # best first; a chunk once, with its best score
    assert "backup note" in out["text"] and "weak" not in out["text"]        # the second subject keeps a place; the bar still holds

    by_query["the backup"].insert(0, hit("previous backup note", "already shown", 0.93))
    again = serve.context(None, {"query": "the chime is back and the backup did not run", "limit": 2,
                                 "seen": ["x:previous backup note#0"]}, each, searches=lambda *a: list(by_query))
    assert again["ids"] == ["x:chime note#0", "x:backup note#0"]

    asked.clear()
    quiet = serve.context(None, {"query": "rename that variable"}, each, searches=lambda *a: [])
    assert quiet["count"] == 0 and quiet["queries"] == [] and asked == []    # nothing to search for: nothing is searched


def test_context_hands_the_message_its_folder_and_the_one_before_to_the_rewriter():
    got = []
    serve.context(None, {"query": "and why?", "previous": "Which monitor is the main one?", "folder": "~/Projects/recall"}, find,
                  searches=lambda settings, query, previous, folder, whole: got.append((query, previous, folder, whole)) or [whole])
    assert got == [("and why?", "Which monitor is the main one?", "~/Projects/recall", "Which monitor is the main one? and why?")]


def test_context_keeps_a_message_from_the_model_when_asked_to(monkeypatch):
    how = []
    monkeypatch.setattr(serve.rewrite, "queries", lambda query, *a, model=True, **kw: how.append(model) or [query])
    serve.context(None, {"query": "which terminal do I use"}, find)
    serve.context(None, {"query": "which terminal do I use", "rewrite": False}, find)
    assert serve.answer(None, json.dumps({"op": "context", "query": "which terminal do I use"}), find, plain=True)["ok"]
    assert how == [True, False, False]          # by request, and always on the plain socket


def test_serve_listens_on_a_plain_socket_too(server):
    plain = serve.plain_socket_path(server)
    for _ in range(100):
        if plain.exists():
            break
        time.sleep(0.02)
    assert plain.name == "recall-plain.sock" and plain.stat().st_mode & 0o777 == 0o600


def test_context_names_learned_and_explicit_memories_with_their_correctable_ids():
    learned = hit("Terminal", "Sam's terminal is WezTerm.", 0.9, ["hermes", "learned", "memory"], day=12)
    saved = hit("Desktop", "Sam runs niri.", 0.8, ["memory"], day=10)
    learned.source, saved.source = "memory:0123456789ab", "memory:abcdef012345"
    result = serve.context(None, {"query": "which terminal"}, lambda *a, **kw: [learned, saved])
    assert result["text"].splitlines() == [
        "- learned from a chat, 2026-11-12 [memory:0123456789ab]: Sam's terminal is WezTerm.",
        "- memory, 2026-11-10 [memory:abcdef012345]: Sam runs niri.",
    ]
    assert result["ids"] == [f"{learned.source}#0", f"{saved.source}#0"]


def test_turn_keeps_a_whole_exchange_but_not_one_with_a_secret():
    kept = []
    record = lambda doc: kept.append(doc) or "new"
    req = {"message": " why is the sink restarting? ", "response": "x" * 9_000, "session_id": "s1", "platform": "cli"}
    assert serve.turn(None, req, record) == {"ok": True, "kept": "new"}
    assert kept[0]["message"] == "why is the sink restarting?" and len(kept[0]["response"]) == 9_000    # not cut to 500
    assert kept[0]["session_id"] == "s1" and kept[0]["platform"] == "cli" and kept[0]["learned"] is False
    assert serve.turn(None, {"message": "hi", "response": ""}, record) == {"ok": True, "kept": "empty"}
    leak = {"message": "use this", "response": "export ANTHROPIC_API_KEY=sk-ant-api03-" + "a" * 40, "session_id": "s1"}
    assert serve.turn(None, leak, record) == {"ok": True, "kept": "secret"} and len(kept) == 1


def test_profile_is_empty_until_one_is_written():
    assert serve.profile(None, lambda s: None) == {"ok": True, "text": ""}
    doc = {"text": "## Setup\n- WezTerm", "written": datetime(2026, 11, 14, 12, tzinfo=timezone.utc)}
    assert serve.profile(None, lambda s: doc) == {"ok": True, "text": "## Setup\n- WezTerm", "written": "2026-11-14T12:00:00+00:00"}


def test_answer_never_raises():
    assert serve.answer(None, b'{"op": "ping"}') == {"ok": True}
    assert serve.answer(None, b"not json")["ok"] is False
    assert serve.answer(None, b"[1, 2]")["ok"] is False
    assert "unknown op" in serve.answer(None, b'{"op": "drop"}')["error"]

    def broken(*a, **kw):
        raise RuntimeError("atlas is down")

    assert serve.answer(None, b'{"op": "context", "query": "x"}', broken) == {"ok": False, "error": "RuntimeError: atlas is down"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A real `recall serve` on a temporary socket, with search replaced by `find`."""
    monkeypatch.setattr(serve.search, "search", find)
    monkeypatch.setattr(serve, "profile", lambda settings: {"ok": True, "text": PROFILE})
    monkeypatch.setattr(serve, "turn", lambda settings, req: KEPT.append(req) or {"ok": True, "kept": "new"})
    monkeypatch.setattr(serve, "status", lambda settings: {
        "ok": True, "memories": 12, "learned": 5, "retired": 2, "unread_turns": 3,
        "last_read": "2026-11-14T19:00:00+00:00", "profile_written": None})
    KEPT.clear()
    path = tmp_path / "recall.sock"
    threading.Thread(target=serve.run, args=(None, path, lambda line: None), daemon=True).start()
    for _ in range(100):
        if path.exists():
            break
        time.sleep(0.02)
    assert path.stat().st_mode & 0o777 == 0o600
    return path


@pytest.fixture
def plugin(monkeypatch):
    """The Hermes plugin, loaded against a stand-in for Hermes's own base module."""
    base = types.ModuleType("agent.memory_provider")

    class MemoryProvider:
        pass

    class RecallStatus:
        def __init__(self, provider_label, count):
            self.provider_label, self.count = provider_label, count

    base.MemoryProvider, base.RecallStatus = MemoryProvider, RecallStatus
    base.is_trivial_prompt = lambda text: not (text or "").strip() or bool(re.fullmatch(r"(ok|yes|thanks)[.!]*", text.strip(), re.I))
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.memory_provider", base)
    spec = importlib.util.spec_from_file_location("hermes_recall_plugin", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def provider(plugin, tmp_path, sock, **settings):
    (tmp_path / "recall.json").write_text(json.dumps({"socket": str(sock), "timeout": 2, **settings}))
    p = plugin.RecallMemoryProvider()
    p.initialize("s1", hermes_home=str(tmp_path), platform="cli")
    return p


def test_plugin_recalls_through_the_socket(server, plugin, tmp_path):
    p = provider(plugin, tmp_path, server)
    text = p.prefetch("why did syncd stop?")
    assert text.startswith("From recall") and "syncd was failing" in text and "Hermes MEMORY.md" not in text
    assert p.recall_status().count == 2 and p.recall_status().provider_label == "recall"
    assert "# recall" in p.system_prompt_block() and p.get_tool_schemas() == [] and p.name == "recall"
    p.prefetch("why did syncd stop?", session_id="20261111_120000_abc")
    _, kw = find.calls[-1]                                  # Hermes chats on, notifications and its own memory files off
    assert kw["include_events"] is True and kw["exclude_tags"] == ["desktop-notification", "digest", "hermes-memory"]

    assert p.prefetch("thanks!") == "" and p.recall_status() is None       # small talk: no search, no stale indicator
    strict = provider(plugin, tmp_path, server, min_score=0.99)
    assert strict.prefetch("why did syncd stop?") == "" and strict.recall_status() is None


def test_plugin_fails_open_and_stays_quiet_for_helpers(server, plugin, tmp_path):
    down = provider(plugin, tmp_path, tmp_path / "missing.sock")
    assert down.prefetch("why did syncd stop?") == ""
    cron = plugin.RecallMemoryProvider()
    cron.initialize("s2", hermes_home=str(tmp_path), agent_context="cron")
    assert cron.prefetch("why did syncd stop?") == "" and cron.system_prompt_block() == ""
    seen = []
    plugin.register(types.SimpleNamespace(register_memory_provider=seen.append))
    assert isinstance(seen[0], plugin.RecallMemoryProvider)
    assert plugin.load_config(str(tmp_path / "nowhere"))["limit"] == 4


def test_store_is_refused_unless_the_instance_turns_it_on(monkeypatch):
    monkeypatch.delenv("RECALL_SERVE_STORE", raising=False)
    saved = []
    reply = serve.answer(None, json.dumps({"op": "store", "message": "hi", "response": "hello"}), save=lambda s, ev: saved.append(ev) or 1)
    assert reply["ok"] is False and "RECALL_SERVE_STORE" in reply["error"] and saved == []


def test_store_saves_one_exchange_as_a_hermes_event(monkeypatch):
    monkeypatch.setenv("RECALL_SERVE_STORE", "1")
    saved = []
    req = {"op": "store", "message": " what is my plan? ", "response": "x" * 9000, "session_id": "s1", "platform": "cli"}
    reply = serve.answer(None, json.dumps(req), save=lambda s, ev: saved.append(ev) or len(ev))
    assert reply == {"ok": True, "stored": 1}
    (event,) = saved[0]
    assert event["source"] == "hermes" and event["kind"] == "cli"
    assert event["body"].startswith("Me: what is my plan?\nHermes: xxx") and len(event["body"]) < 6100
    assert json.loads(event["meta"]) == {"session_id": "s1", "platform": "cli"}
    assert serve.answer(None, json.dumps({"op": "store", "message": " ", "response": ""}), save=lambda s, ev: 1) == {"ok": True, "stored": 0}


def test_plugin_does_not_repeat_itself_within_a_conversation(server, plugin, tmp_path):
    p = provider(plugin, tmp_path, server)
    first = p.prefetch("why did syncd stop?", session_id="chat-1")
    assert "syncd was failing" in first and "niri" in first and p.recall_status().count == 2
    assert p.prefetch("why did syncd stop?", session_id="chat-1") == "" and p.recall_status() is None
    assert "syncd was failing" in p.prefetch("why did syncd stop?", session_id="chat-2")     # another conversation has not seen it
    p.on_session_switch("chat-1", rewound=True)                                                   # cut back: it may get it again
    assert "syncd was failing" in p.prefetch("why did syncd stop?", session_id="chat-1")
    for i in range(6):
        p.prefetch("why did syncd stop?", session_id=f"other-{i}")
    assert len(p._seen) == plugin.KEPT_CONVERSATIONS


def test_plugin_sends_the_message_before_a_follow_up(server, plugin, tmp_path):
    p = provider(plugin, tmp_path, server)
    p.on_turn_start(2, "and the other one?", previous_message="Which monitor is the main one on the desktop?")
    p.prefetch("and the other one?", session_id="chat-1")
    assert find.calls[-1][0] == "Which monitor is the main one on the desktop? and the other one?"
    p.on_session_switch("chat-9", reset=True)
    p.prefetch("and the other one?", session_id="chat-9")
    assert find.calls[-1][0] == "and the other one?"


def test_plugin_hands_each_exchange_over_whole_and_carries_the_profile(server, plugin, tmp_path):
    p = provider(plugin, tmp_path, server)
    block = p.system_prompt_block()
    assert "## What recall knows about the user" in block and block.endswith(PROFILE)
    p.sync_turn("why is the sink restarting?", "y" * 3_000, session_id="chat-1")
    assert KEPT == [{"op": "turn", "message": "why is the sink restarting?", "response": "y" * 3_000,
                     "session_id": "chat-1", "platform": "cli"}]

    quiet = provider(plugin, tmp_path, server, learn=False, profile=False)
    quiet.sync_turn("another question entirely", "an answer", session_id="chat-2")
    assert len(KEPT) == 1 and "What recall knows" not in quiet.system_prompt_block()

    cron = plugin.RecallMemoryProvider()
    (tmp_path / "recall.json").write_text(json.dumps({"socket": str(server)}))
    cron.initialize("s2", hermes_home=str(tmp_path), agent_context="cron")
    cron.sync_turn("scheduled work", "report", session_id="cron-1")
    assert len(KEPT) == 1


def test_plugin_for_an_instance_that_stores_turns_asks_for_no_profile_and_no_learning(server, plugin, tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_SERVE_STORE", "1")
    stored = []
    monkeypatch.setattr(serve, "store", lambda settings, req, save=None: stored.append(req) or {"ok": True, "stored": 1})
    p = provider(plugin, tmp_path, server, store_turns=True)
    assert p.system_prompt_block() == plugin.PRIVATE_BLOCK
    p.sync_turn("a private question", "a private answer", session_id="chat-1")
    for _ in range(100):
        if stored:
            break
        time.sleep(0.02)
    assert stored[0]["op"] == "store" and KEPT == []


def test_plugin_status_line_and_an_older_server(server, plugin, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: tmp_path))
    p = provider(plugin, tmp_path, server)
    shown = p.get_status_config({})
    assert shown["summary"] == "✓ connected · 12 memories, 5 learned from chats, 2 retired"
    assert shown["last conversation read"] == "2026-11-14" and shown["profile written"] == "never"
    assert shown["exchanges waiting to be read"] == 3

    # A server from before these requests existed answers "unknown op"; the plugin carries on without them.
    monkeypatch.setattr(serve, "profile", lambda settings: {"ok": False, "error": "unknown op 'profile'"})
    monkeypatch.setattr(serve, "turn", lambda settings, req: {"ok": False, "error": "unknown op 'turn'"})
    old = provider(plugin, tmp_path, server)
    assert "What recall knows" not in old.system_prompt_block() and "# recall" in old.system_prompt_block()
    old.sync_turn("a question", "an answer", session_id="chat-1")
    assert "syncd was failing" in old.prefetch("why did syncd stop?", session_id="chat-1")
    (tmp_path / "recall.json").write_text(json.dumps({"socket": str(tmp_path / "missing.sock")}))
    assert p.get_status_config({})["summary"].startswith("✗ recall is not answering")


def test_context_returns_structured_items():
    find.calls.clear()
    out = serve.context(None, {"query": "what happened with syncd and niri"}, find)
    assert len(out["items"]) == out["count"]
    first = out["items"][0]
    assert first["label"] == "Session: syncd stopped" and first["date"] == "2026-11-09"
    assert first["source"] == "x:Session: syncd stopped" and first["score"] == 0.91
    assert first["text"] and "\n" not in first["text"]


NOTE = """Claude Code session in ~/Projects/x, 2026-11-09.

## Done
- Built the thing.

## Still open
- Nothing is pushed to GitHub.
- The Gmail connector needs
  reconnecting.

## Where
- ~/Projects/x"""


def test_still_open_reads_only_its_section():
    assert serve.still_open(NOTE) == ["Nothing is pushed to GitHub.", "The Gmail connector needs reconnecting."]
    assert serve.still_open("## Done\n- all of it") == []


def test_rejoin_drops_the_chunk_overlap():
    from recall import chunk

    long = "\n\n".join(f"Paragraph {i}. " + "words " * 60 for i in range(8)) + "\n\n" + NOTE
    pieces = chunk.split(long)
    assert len(pieces) > 2
    assert serve.rejoin(pieces).count("Paragraph 3.") == 1
    assert serve.still_open(serve.rejoin(pieces))[0] == "Nothing is pushed to GitHub."


class Stored:
    """What open_items asks its store: which items are closed, and what kind each one is."""

    def __init__(self, closed=(), kinds=None):
        self.gone, self.sorted = set(closed), dict(kinds or {})

    def closed(self, ids):
        return self.gone & set(ids)

    def kinds(self, sources):
        return self.sorted


def test_open_items_groups_notes_newest_first():
    from recall import chunk

    def rows(source, title, day, text, tags=("session-note", "claude"), cwd="/home/x/Projects/x"):
        return [{"source": source, "title": title, "chunk_index": i, "text": t, "tags": list(tags),
                 "created_at": datetime(2026, 11, day, 12, tzinfo=timezone.utc), "session": {"cwd": cwd}}
                for i, t in enumerate(chunk.split(text))]

    data = (rows("session:a", "Session: Older work (2026-11-08)", 8, NOTE)
            + rows("session:b", "Session: Newer work (2026-11-10)", 10, NOTE.replace("pushed", "merged"))
            + rows("session:c", "Session: Nothing left (2026-11-11)", 11, "## Done\n- all"))
    seen = {}

    def load(settings, since):
        seen["since"] = since
        return data

    out = serve.open_items(None, {"days": 999}, now=datetime(2026, 11, 14, tzinfo=timezone.utc), load=load,
                           store=Stored())
    assert out["days"] == 90 and seen["since"] == datetime(2026, 8, 16, tzinfo=timezone.utc)
    assert [n["source"] for n in out["notes"]] == ["session:b", "session:a"]
    assert out["notes"][0]["title"] == "Newer work" and out["notes"][0]["kind"] == "claude"
    assert out["notes"][0]["items"][0] == "Nothing is merged to GitHub."
    assert out["notes"][0]["ids"][0].startswith("open:") and len(out["notes"][0]["ids"]) == len(out["notes"][0]["items"])

    # an item a later session settled leaves the list, and a note with nothing left leaves with it
    gone = set(out["notes"][0]["ids"]) | {out["notes"][1]["ids"][0]}
    after = serve.open_items(None, {"days": 999}, now=datetime(2026, 11, 14, tzinfo=timezone.utc), load=load,
                             store=Stored(gone))
    assert [n["source"] for n in after["notes"]] == ["session:a"]
    assert after["notes"][0]["items"] == out["notes"][1]["items"][1:]
    assert out["notes"][0]["kinds"] == ["other", "other"]                # nothing sorted yet

    # sorted by kind: the owner's step first, a caveat last; caveats and ideas older than a week drop out
    pushed, gmail = out["notes"][1]["ids"]
    kinds = {pushed: "check", gmail: "step", out["notes"][0]["ids"][0]: "idea", out["notes"][0]["ids"][1]: "todo"}
    at = dict(now=datetime(2026, 11, 14, tzinfo=timezone.utc), load=load, store=Stored(kinds=kinds))
    fresh = serve.open_items(None, {"days": 30}, **at)
    assert fresh["notes"][1]["kinds"] == ["step", "check"] and fresh["notes"][1]["ids"] == [gmail, pushed]
    assert fresh["notes"][0]["kinds"] == ["todo", "idea"]
    later = dict(at, now=datetime(2026, 11, 18, tzinfo=timezone.utc))      # session:a is now 9 days old, session:b 8
    aged = serve.open_items(None, {"days": 30}, **later)
    assert [n["kinds"] for n in aged["notes"]] == [["todo"], ["step"]]
    assert (fresh["hidden"], aged["hidden"]) == (0, 2)                    # and are counted, so a reader can say so
    everything = serve.open_items(None, {"days": 30, "all": True}, **later)
    assert [n["kinds"] for n in everything["notes"]] == [["todo", "idea"], ["step", "check"]] and everything["hidden"] == 0
    assert serve.open_items(None, {"days": 30, "kinds": ["step"]}, **later)["hidden"] == 0   # only of the kinds asked for
    only = serve.open_items(None, {"days": 30, "kinds": ["step"]}, **at)
    assert [n["source"] for n in only["notes"]] == ["session:a"] and only["notes"][0]["items"] == ["The Gmail connector needs reconnecting."]


def test_answer_routes_open_items(monkeypatch):
    monkeypatch.setattr(serve, "open_items", lambda settings, req: {"ok": True, "notes": [], "days": req["days"]})
    assert serve.answer(None, '{"op": "open_items", "days": 3}') == {"ok": True, "notes": [], "days": 3}


def test_plugin_asks_the_hosted_recall_with_the_agent_key(plugin, tmp_path, monkeypatch):
    sent = []

    class Reply:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.body).encode()

    def urlopen(req, timeout):
        sent.append((req.full_url, req.get_header("Authorization"), json.loads(req.data), timeout))
        return Reply({"ok": True, "count": 1, "text": "- memory: WezTerm", "ids": ["memory:1#0"]})

    monkeypatch.setattr(plugin.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("RECALL_AGENT_KEY", "rk_test")
    p = provider(plugin, tmp_path, tmp_path / "unused.sock", url="https://recall.example/serve", profile=False)
    text = p.prefetch("which terminal do I use?", session_id="s1")
    assert text.startswith("From recall") and "WezTerm" in text and p.recall_status().count == 1
    url, auth, body, _ = sent[-1]
    assert url == "https://recall.example/serve" and auth == "Bearer rk_test" and body["op"] == "context"
    monkeypatch.delenv("RECALL_AGENT_KEY")
    assert p.prefetch("which terminal again?") == ""          # no key: the turn goes on without recall


def test_catch_up_lists_every_session_newest_first_with_what_it_left_open():
    from recall import chunk

    def rows(source, title, day, text, tags):
        return [{"source": source, "title": title, "chunk_index": i, "text": t, "tags": list(tags),
                 "created_at": datetime(2026, 11, day, 12, tzinfo=timezone.utc), "session": {"cwd": "/srv/proj"}}
                for i, t in enumerate(chunk.split(text))]

    data = (rows("session:a", "Session: Older work (2026-11-08)", 8, NOTE, ("session-note", "claude"))
            + rows("session:hermes:b", "Session: Chat with Hermes (2026-11-12)", 12, "## Done\n- all", ("session-note", "hermes")))
    profile = {"text": "**Who he is**\n- Sam.", "written": datetime(2026, 11, 13, tzinfo=timezone.utc)}
    text = serve.catch_up(None, 7, now=datetime(2026, 11, 14, tzinfo=timezone.utc), load=lambda s, d: data,
                          load_profile=lambda s: profile, store=Stored(kinds={"open:" + "0" * 12: "step"}))
    assert text.startswith("# Who the user is (profile written 2026-11-13)\n**Who he is**")
    chat, older = text.index("Chat with Hermes"), text.index("Older work")
    assert chat < older and "(Hermes; session:hermes:b)" in text and "(/srv/proj; session:a)" in text
    assert "    open: Nothing is pushed to GitHub." in text
    bare = serve.catch_up(None, 7, now=datetime(2026, 11, 14, tzinfo=timezone.utc), load=lambda s, d: [], with_profile=False,
                          store=Stored())
    assert "Who the user is" not in bare and "none" in bare
