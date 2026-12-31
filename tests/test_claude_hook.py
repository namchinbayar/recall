import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

HOOK = Path(__file__).parents[1] / "contrib" / "claude-hook" / "recall_claude_hook.py"
SESSION = "0b1f6c1e-aaaa-4bbb-8ccc-000000000001"


@pytest.fixture
def hook(tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_CLAUDE_HOOK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("RECALL_CLAUDE_HOOK_CONFIG", str(tmp_path / "claude-hook.toml"))
    monkeypatch.delenv("RECALL_OWNER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    spec = importlib.util.spec_from_file_location("recall_claude_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recall:
    """Stands in for `recall serve`: records each request and answers from a table."""

    def __init__(self, **replies):
        self.asked: list[dict] = []
        self.replies = {"profile": {"ok": True, "text": "**Who he is**\n- Ada, a developer."},
                        "open_items": {"ok": True, "notes": []},
                        "context": {"ok": True, "count": 0, "text": "", "ids": []},
                        "turn": {"ok": True, "kept": "new"}, **replies}

    def __call__(self, request, timeout):
        self.asked.append(request)
        reply = self.replies[request["op"]]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ops(self):
        return [r["op"] for r in self.asked]


def call(hook, which, recall, **event):
    line = hook.run(which, json.dumps({"session_id": SESSION, **event}), hook.load_config(), recall)
    if not line:
        return ""
    out = json.loads(line)["hookSpecificOutput"]
    assert out["hookEventName"] == hook.EVENTS[which]
    return out["additionalContext"]


FOUND = {"ok": True, "count": 1, "text": "- memory, 2026-11-10: Ada runs niri on CachyOS.", "ids": ["memory:aa#0"]}


def test_a_prompt_gets_what_recall_holds_once_and_a_follow_up_is_searched_with_the_prompt_before_it(hook):
    recall = Recall(context=FOUND)
    text = call(hook, "prompt", recall, prompt="Which compositor do I run on the desktop?")
    assert text.startswith("From recall, the user's shared knowledge base") and text.endswith(FOUND["text"])
    first = recall.asked[0]
    assert (first["op"], first["query"], first["seen"], first["previous"], first["session_id"]) == (
        "context", "Which compositor do I run on the desktop?", [], "", SESSION)
    assert first["exclude_tags"] == ["desktop-notification", "digest"] and first["include_events"] is True

    call(hook, "prompt", recall, prompt="and the bar?")
    second = recall.asked[1]
    assert second["seen"] == ["memory:aa#0"] and second["previous"] == "Which compositor do I run on the desktop?"


def test_prompts_that_name_no_subject_are_not_searched(hook):
    recall = Recall(context=FOUND)
    for prompt in ("yes", "ok!", "  continue. ", "/compact", "/review the sink", "<task-notification>done</task-notification>", "",
                   "Yes, fix it", "Yes, both accounts", "not yet", "Sure, go ahead", "no thanks"):
        assert call(hook, "prompt", recall, prompt=prompt) == ""
    assert recall.asked == []
    assert call(hook, "prompt", recall, prompt="/review the retry logic in the sink service")
    assert recall.asked[0]["query"] == "the retry logic in the sink service"
    assert hook.searchable("k8s ingress is failing") and hook.searchable("note the date")
    assert hook.searchable("and the bar?") and hook.searchable("notes on the sink")       # short, but they name a subject
    assert hook.searchable("yes, and move the sink to the new broker too")                # a reply that goes on to ask


def test_files_of_the_project_claude_is_in_are_not_recalled(hook, tmp_path):
    home = tmp_path / "home"
    recall = Recall(context=FOUND)
    ask = lambda cwd: (call(hook, "prompt", recall, prompt="How does the sink start after a reboot?", cwd=cwd), recall.asked[-1])[1]
    assert ask(str(home / "Projects" / "app"))["exclude_sources"] == [f"file:{home}/Projects/app/"]
    assert ask(str(home / "Projects" / "app" / ".claude" / "worktrees" / "fix-1"))["exclude_sources"] == [f"file:{home}/Projects/app/"]
    assert ask(str(home / "Projects" / "app"))["folder"] == "~/Projects/app"              # recall searches with the project's name
    assert ask(str(home / "Projects" / "app" / ".claude" / "worktrees" / "fix-1"))["folder"] == "~/Projects/app"
    assert ask(str(home))["folder"] == "~" and "folder" not in ask("")
    for everything in (str(home), str(home) + "/", str(tmp_path), "/", "", "relative/path"):   # home or above it: nothing is "the project"
        assert "exclude_sources" not in ask(everything)
    (tmp_path / "claude-hook.toml").write_text("skip_project_files = false\n")
    assert "exclude_sources" not in ask(str(home / "Projects" / "app"))


def test_recall_down_or_refusing_adds_nothing_and_holds_nothing_up(hook, capsys, tmp_path, monkeypatch):
    for failure in (OSError("connection refused"), {"ok": False, "error": "VoyageError: 429"}):
        assert call(hook, "prompt", Recall(context=failure), prompt="Which compositor do I run on the desktop?") == ""
    err = capsys.readouterr().err
    assert "lookup failed: connection refused" in err and "lookup refused: VoyageError: 429" in err

    monkeypatch.setenv("RECALL_SOCKET", str(tmp_path / "no-such.sock"))     # the real path: nothing is listening
    assert hook.run("prompt", json.dumps({"session_id": SESSION, "prompt": "Which compositor do I run?"})) == ""
    assert hook.main(["recall-claude-hook", "nonsense"]) == 0


def test_a_session_starts_with_the_profile_and_what_this_folder_left_open(hook, tmp_path):
    home = tmp_path / "home"
    notes = [
        {"title": "Sink restarts", "date": "2026-11-27T08:00:00+00:00", "folder": "~/Projects/recall",
         "items": ["Restart the sink after the next boot.", "Check the DNS wait."], "ids": ["open:1", "open:2"]},
        {"title": "From a worktree", "date": "2026-11-26T08:00:00+00:00", "folder": "~/Projects/recall/.claude/worktrees/fix-1",
         "items": ["Merge the branch."], "ids": ["open:3"]},
        {"title": "Elsewhere", "date": "2026-11-27T09:00:00+00:00", "folder": "~/Projects/other", "items": ["Not this one."], "ids": ["open:4"]},
        {"title": "No folder", "date": "2026-11-27T09:00:00+00:00", "folder": None, "items": ["Nor this."], "ids": ["open:5"]},
    ]
    recall = Recall(open_items={"ok": True, "notes": notes})
    text = call(hook, "start", recall, source="startup", cwd=str(home / "Projects" / "recall"))
    assert text.startswith("recall is the user's shared knowledge base")
    assert "## What recall knows about the user\n" in text and "- Ada, a developer." in text
    assert "Sink restarts (2026-11-27):\n- Restart the sink after the next boot. [open:1]\n- Check the DNS wait. [open:2]" in text
    assert "From a worktree (2026-11-26):\n- Merge the branch. [open:3]" in text
    assert "Not this one" not in text and "Nor this" not in text and "close_open_item" in text
    assert recall.ops() == ["profile", "open_items"]

    # Resumed: the transcript still has all of it. Compacted or cleared: it does not.
    assert call(hook, "start", recall, source="resume", cwd=str(home)) == ""
    assert call(hook, "start", recall, source="compact", cwd=str(home)).startswith("recall is")


def test_start_settings_and_a_missing_profile(hook, tmp_path):
    (tmp_path / "claude-hook.toml").write_text('owner = "Ada"\nopen_items = 1\nlearn = false\ntimeout = 2\nlimit = true\n')
    config = hook.load_config()
    assert (config["owner"], config["open_items"], config["learn"], config["timeout"], config["limit"]) == ("Ada", 1, False, 2.0, 4)
    notes = [{"title": "T", "date": "2026-11-27", "folder": "/srv/app", "items": ["one", "two", "three"], "ids": ["open:1", "open:2", "open:3"]}]
    recall = Recall(profile=OSError("down"), open_items={"ok": True, "notes": notes})
    text = call(hook, "start", recall, source="startup", cwd="/srv/app")
    assert text.startswith("recall is Ada's shared knowledge base") and "keeps the lasting facts" not in text
    assert "What recall knows" not in text and "T (2026-11-27):\n- one [open:1]\n(2 more" in text and "- two" not in text
    assert "(2 more: the open_items tool lists them.)" in text


def test_compaction_lets_a_conversation_be_given_an_item_again(hook):
    recall = Recall(context=FOUND)
    call(hook, "prompt", recall, prompt="Which compositor do I run on the desktop?")
    call(hook, "start", recall, source="compact", cwd="/tmp")
    call(hook, "prompt", recall, prompt="Which bar goes with that compositor?")
    contexts = [r for r in recall.asked if r["op"] == "context"]
    assert contexts[1]["seen"] == [] and contexts[1]["previous"] == ""


def test_a_finished_exchange_goes_to_recall_whole_for_learning(hook, tmp_path):
    recall = Recall()
    cwd = str(tmp_path / "home" / "Projects" / "recall")
    call(hook, "prompt", recall, prompt="Move the sink to the new broker and remember I prefer the repo package.")
    call(hook, "prompt", recall, prompt="ok")                      # steered mid-turn: still their side of it
    call(hook, "prompt", recall, prompt="/clear")
    call(hook, "prompt", recall, prompt="<task-notification>x</task-notification>")
    assert call(hook, "stop", recall, cwd=cwd, last_assistant_message=" Moved. The repo package is in use. ") == ""
    turn = recall.asked[-1]
    assert turn == {"op": "turn", "session_id": SESSION, "agent": "claude", "platform": "~/Projects/recall",
                    "message": "Move the sink to the new broker and remember I prefer the repo package.\n\nok",
                    "response": "Moved. The repo package is in use."}

    # A turn nobody prompted (a background task woke it) and a turn with no closing text are left out.
    before = len(recall.asked)
    call(hook, "stop", recall, cwd=cwd, last_assistant_message="The build finished.")
    call(hook, "prompt", recall, prompt="Now deploy it to the staging worker please.")
    call(hook, "stop", recall, cwd=cwd, last_assistant_message="")
    assert [r["op"] for r in recall.asked[before:]] == ["context"]
    call(hook, "stop", recall, cwd=cwd, last_assistant_message="Deployed.")
    assert recall.asked[-1]["message"] == "Now deploy it to the staging worker please."


def test_learning_off_keeps_nothing_and_a_failed_hand_over_does_not_pile_up(hook, tmp_path):
    recall = Recall(turn=OSError("down"))
    call(hook, "prompt", recall, prompt="Move the sink to the new broker today.")
    call(hook, "stop", recall, last_assistant_message="Moved.")
    assert hook.load_state(SESSION)["prompts"] == []

    (tmp_path / "claude-hook.toml").write_text("learn = false\n")
    quiet = Recall()
    call(hook, "prompt", quiet, prompt="Move the sink to the new broker today.")
    call(hook, "stop", quiet, last_assistant_message="Moved.")
    assert quiet.ops() == ["context"] and hook.load_state(SESSION)["prompts"] == []


def test_sdk_driven_sessions_are_left_alone_and_the_switch_overrides(hook):
    assert hook.skipped({"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}) and hook.skipped({"RECALL_HOOK": "off"})
    assert not hook.skipped({"CLAUDE_CODE_ENTRYPOINT": "sdk-py", "RECALL_HOOK": "on"})
    assert not hook.skipped({"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}) and not hook.skipped({})


def test_state_is_private_survives_odd_ids_and_old_files_are_dropped(hook):
    hook.save_state("../../etc/passwd", {**hook.fresh(), "previous": "x"})
    directory = hook.state_dir()
    assert [p.parent for p in directory.iterdir()] == [directory] and directory.stat().st_mode & 0o777 == 0o700
    assert hook.load_state("../../etc/passwd")["previous"] == "x"

    hook.save_state(SESSION, hook.fresh())
    hook.state_file(SESSION).write_text("not json")
    assert hook.load_state(SESSION) == hook.fresh()
    old = time.time() - 8 * 86400
    os.utime(hook.state_file(SESSION), (old, old))
    hook.prune()
    assert not hook.state_file(SESSION).exists() and len(list(directory.iterdir())) == 1


# ----- away from the socket: the hosted recall over HTTPS ----------------------------------------

class Hosted:
    """A stand-in for the hosted recall's /serve on a local port."""

    def __init__(self, replies=None, status=200, redirect=""):
        import http.server
        import threading
        self.seen: list[tuple[str, str, dict]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append((self.path, self.headers.get("Authorization", ""), body))
                if redirect:
                    self.send_response(302)
                    self.send_header("Location", redirect)
                    self.end_headers()
                    return
                data = json.dumps((replies or {}).get(body.get("op"), {"ok": True})).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hosted():
    made = []

    def make(**options):
        made.append(Hosted(**options))
        return made[-1]
    yield make
    for server in made:
        server.close()


def test_without_the_socket_a_session_asks_the_hosted_recall_with_its_key(hook, hosted, tmp_path, monkeypatch):
    server = hosted(replies={"context": FOUND})
    monkeypatch.setenv("RECALL_URL", server.url)
    monkeypatch.setenv("RECALL_AGENT_KEY", "rk_" + "a" * 48)
    monkeypatch.setenv("RECALL_SOCKET", str(tmp_path / "no.sock"))
    line = hook.run("prompt", json.dumps({"session_id": SESSION, "prompt": "Which compositor do I run on the desktop?"}))
    assert FOUND["text"] in json.loads(line)["hookSpecificOutput"]["additionalContext"]
    path, sent_key, body = server.seen[0]
    assert (path, sent_key, body["op"]) == ("/serve", "Bearer rk_" + "a" * 48, "context")


def test_the_socket_wins_when_it_is_there(hook, tmp_path, monkeypatch):
    sock = tmp_path / "recall.sock"
    sock.touch()
    monkeypatch.setenv("RECALL_SOCKET", str(sock))
    monkeypatch.setenv("RECALL_URL", "https://recall.example.com")
    asked = []
    monkeypatch.setattr(hook, "ask_socket", lambda path: asked.append(path) or "socket")
    monkeypatch.setattr(hook, "ask_online", lambda *a: "online")
    assert hook.transport(hook.load_config()) == "socket" and asked == [str(sock)]
    sock.unlink()
    assert hook.transport(hook.load_config()) == "online"
    monkeypatch.delenv("RECALL_URL")
    assert hook.transport(hook.load_config()) == "socket"       # nothing else to ask: the note says the socket is missing


def test_the_plugins_options_name_the_address_the_key_and_the_owner(hook, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_URL", "https://recall.example.com/")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_AGENT_KEY", " rk_plugin ")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_OWNER", "Ada")
    config = hook.load_config()
    assert (config["url"], config["owner"], hook.agent_key(config)) == ("https://recall.example.com/", "Ada", "rk_plugin")
    monkeypatch.setenv("RECALL_AGENT_KEY", "rk_env")
    monkeypatch.setenv("RECALL_URL", "https://other.example.com")
    config = hook.load_config()
    assert (config["url"], hook.agent_key(config)) == ("https://other.example.com", "rk_env")


def test_the_key_travels_only_over_https_and_only_to_serve(hook):
    assert hook.serve_url("https://recall.example.com") == "https://recall.example.com/serve"
    assert hook.serve_url("https://recall.example.com/serve/") == "https://recall.example.com/serve"
    assert hook.serve_url("https://example.com/recall?x=1#y") == "https://example.com/recall/serve"
    assert hook.serve_url("http://localhost:8765") == "http://localhost:8765/serve"
    for bad in ("http://recall.example.com", "recall.example.com", "ftp://recall.example.com", ""):
        with pytest.raises(ValueError):
            hook.serve_url(bad)


def test_a_refusal_carries_its_reason_and_a_redirect_is_not_followed(hook, hosted, capsys):
    refused = hosted(replies={"profile": {"ok": False, "error": "sign-in or agent key required"}}, status=401)
    assert hook.ask_online(refused.url, "rk_x")({"op": "profile"}, 2.0) == {"ok": False, "error": "sign-in or agent key required"}
    elsewhere = hosted()
    moved = hosted(redirect=elsewhere.url + "/serve")
    with pytest.raises(OSError):
        hook.ask_online(moved.url, "rk_x")({"op": "profile"}, 2.0)
    assert elsewhere.seen == []                                  # the key went nowhere else
    with pytest.raises(ValueError, match="no agent key"):
        hook.ask_online(refused.url, "")({"op": "profile"}, 2.0)


def test_a_hosted_recall_that_is_down_holds_nothing_up(hook, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RECALL_URL", "http://127.0.0.1:9")       # nothing listens there
    monkeypatch.setenv("RECALL_AGENT_KEY", "rk_" + "a" * 48)
    monkeypatch.setenv("RECALL_SOCKET", str(tmp_path / "no.sock"))
    assert hook.run("prompt", json.dumps({"session_id": SESSION, "prompt": "Which compositor do I run?"})) == ""
    assert "lookup failed" in capsys.readouterr().err
    start = json.loads(hook.run("start", json.dumps({"session_id": SESSION, "cwd": "/srv/app"})))
    assert "recall is the user's shared knowledge base" in start["hookSpecificOutput"]["additionalContext"]


def test_the_plugin_runs_this_script_for_the_three_events():
    root = HOOK.parent
    manifest = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "recall" and manifest["userConfig"]["agent_key"]["sensitive"] is True
    assert set(manifest["userConfig"]) == {"url", "agent_key", "owner"}
    hooks = json.loads((root / "hooks" / "hooks.json").read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "Stop"}
    for event, which in (("SessionStart", "start"), ("UserPromptSubmit", "prompt"), ("Stop", "stop")):
        command = hooks[event][0]["hooks"][0]["command"]
        assert command == f'python3 "${{CLAUDE_PLUGIN_ROOT}}"/{HOOK.name} {which}'
    market = json.loads((HOOK.parents[2] / ".claude-plugin" / "marketplace.json").read_text())
    entry = market["plugins"][0]
    assert entry["name"] == manifest["name"] and (HOOK.parents[2] / entry["source"]).resolve() == root


# ----- Codex: the same events, another name on the exchange ---------------------------------------

def test_codex_runs_the_same_hooks_and_its_exchange_is_marked_codex(hook, monkeypatch):
    recall = Recall(context=FOUND)
    config = hook.load_config()
    event = {"session_id": SESSION, "cwd": "/srv/app", "hook_event_name": "UserPromptSubmit", "turn_id": "t1",
             "model": "some-model", "prompt": "Which compositor do I run on the desktop?"}
    line = hook.run("prompt", json.dumps(event), config, recall, agent="codex")
    assert json.loads(line)["hookSpecificOutput"] == {
        "hookEventName": "UserPromptSubmit", "additionalContext": json.loads(line)["hookSpecificOutput"]["additionalContext"]}
    stop = {"session_id": SESSION, "cwd": "/srv/app", "stop_hook_active": False, "last_assistant_message": "niri."}
    assert hook.run("stop", json.dumps(stop), config, recall, agent="codex") == ""     # Stop takes JSON or nothing
    assert recall.asked[-1]["op"] == "turn" and recall.asked[-1]["agent"] == "codex"
    call(hook, "prompt", recall, prompt="And which bar do I run next to it on the desktop?")
    call(hook, "stop", recall, last_assistant_message="waybar.")
    assert recall.asked[-1]["agent"] == "claude"
    # A Codex started from inside an SDK-driven Claude session inherits its entry point, and is still served.
    assert not hook.skipped({"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}, agent="codex")
    assert hook.skipped({"RECALL_HOOK": "off"}, agent="codex")


def test_the_agent_is_named_on_the_command_line(hook, monkeypatch, capsys):
    import io
    seen = []
    monkeypatch.setattr(hook, "run", lambda which, raw, agent="claude": seen.append((which, agent)) or "")
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    for argv in (["h", "stop"], ["h", "stop", "--agent", "codex"], ["h", "stop", "--agent", "other"],
                 ["h", "stop", "codex"], ["h", "stop", "--model", "codex"]):
        monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
        assert hook.main(argv) == 0
    assert seen == [("stop", "claude"), ("stop", "codex")] and capsys.readouterr().err.count("usage:") == 3


def test_the_codex_example_runs_the_script_as_codex():
    hooks = json.loads((HOOK.parent / "codex-hooks.example.json").read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "Stop"}
    for event, which in (("SessionStart", "start"), ("UserPromptSubmit", "prompt"), ("Stop", "stop")):
        assert hooks[event][0]["hooks"][0]["command"].endswith(f"recall-claude-hook {which} --agent codex")


def test_a_session_start_has_time_for_both_of_its_requests_to_a_far_away_recall(hook):
    need = 2 * hook.DEFAULTS["online_timeout"]
    for name, key in (("settings.example.json", "hooks"), ("codex-hooks.example.json", "hooks"), ("hooks/hooks.json", "hooks")):
        start = json.loads((HOOK.parent / name).read_text())[key]["SessionStart"][0]["hooks"][0]
        assert start["timeout"] > need, name
