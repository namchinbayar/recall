import json

import pytest

from recall import rewrite


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    """No test reaches a model: the setting is off and the real call fails loudly if it is made."""
    monkeypatch.delenv("RECALL_REWRITE_MODEL", raising=False)
    monkeypatch.setattr(rewrite, "_ask", lambda *a: pytest.fail("a test called the model"))


def answer(*queries):
    return lambda model, system, prompt: json.dumps({"queries": list(queries)})


def test_the_project_is_the_folders_name_and_home_is_none(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert rewrite.project_name("~/Projects/recall") == "recall" and rewrite.project_name("/srv/app/") == "app"
    for none in ("", "~", "~/", str(tmp_path), "~/.config", "  "):
        assert rewrite.project_name(none) == ""


def test_a_message_is_searched_as_typed_with_its_projects_name():
    assert rewrite.plain("could the layout be simpler?") == ["could the layout be simpler?"]
    assert rewrite.plain("could the layout be simpler?", "~/Projects/recall") == ["recall project: could the layout be simpler?"]
    assert rewrite.plain("is Recall's layout too busy?", "~/Projects/recall") == ["is Recall's layout too busy?"]
    assert rewrite.plain("the recalled items repeat", "~/Projects/recall") == ["recall project: the recalled items repeat"]   # another word


def test_a_message_with_two_subjects_is_also_searched_one_at_a_time():
    assert rewrite.parts("fix the chime on the speaker, and also the mouse buttons are dead again") == [
        "fix the chime on the speaker", "the mouse buttons are dead again"]
    assert rewrite.parts("use my about file for the tone. separately, can you check why the backup did not run") == [
        "use my about file for the tone.", "can you check why the backup did not run"]
    assert rewrite.parts("why did the nightly backup not run?") == []                 # one subject
    assert rewrite.parts("the backup did not run. why?") == []                        # "why?" names nothing alone
    both = "the chime is back. also, the backup did not run"
    assert rewrite.plain(both) == [both, "the chime is back.", "the backup did not run"]
    many = "one thing here. two things there. three things now. four things then"
    assert len(rewrite.plain(many)) == rewrite.MAX_QUERIES and rewrite.plain(many)[0] == many


def test_a_model_adds_searches_next_to_the_message_as_typed():
    seen = []

    def ask(model, system, prompt):
        seen.append((system, json.loads(prompt)))
        return json.dumps({"queries": ["Echo Dot reconnect chime", "  echo dot   reconnect chime ", "x" * 900]})

    found = rewrite.queries("the speaker chimes when it reconnects", "earlier message", "~", profile=lambda: "Echo Dot is the speaker.", ask=ask)
    assert found[:2] == ["the speaker chimes when it reconnects", "Echo Dot reconnect chime"]   # typed first, repeats dropped
    assert len(found) == 3 and len(found[2]) == rewrite.MAX_CHARS
    system, prompt = seen[0]
    assert "Echo Dot is the speaker." in system
    assert prompt == {"folder": "~", "message_before": "earlier message", "message": "the speaker chimes when it reconnects"}
    assert rewrite.queries("could the layout be simpler?", folder="~/Projects/recall", ask=answer("recall web app layout"))[0] == (
        "recall project: could the layout be simpler?")


def test_a_caller_can_keep_its_messages_from_the_model():
    asked = []
    found = rewrite.queries("the speaker chimes when it reconnects", ask=lambda *a: asked.append(a) or "{}", model=False)
    assert found == ["the speaker chimes when it reconnects"] and asked == []


def test_a_model_that_finds_nothing_to_search_for_means_no_search():
    assert rewrite.queries("rename that variable and rerun the tests", ask=answer()) == []


def test_without_a_usable_answer_the_plain_way_is_used():
    typed = "the chime is back. also, the backup did not run"
    for bad in (lambda *a: None, lambda *a: "not json", lambda *a: json.dumps({"queries": "one"}),
                lambda *a: json.dumps({"queries": [1, 2]}), lambda *a: json.dumps({"other": []})):
        assert rewrite.queries(typed, ask=bad) == rewrite.plain(typed)
    assert rewrite.queries(typed) == rewrite.plain(typed)                              # no model set: none is asked
    assert rewrite.with_model(typed) is None


def test_a_short_follow_up_joined_with_the_message_before_it_stays_one_search():
    whole = "Which monitor is the main one? and the other one?"
    assert rewrite.queries("and the other one?", "Which monitor is the main one?", whole=whole) == [whole]
    assert rewrite.queries("and the other one?", "Which monitor is the main one?", "~/Projects/recall", whole) == [f"recall project: {whole}"]


def test_the_model_is_asked_only_when_it_is_set_and_its_failures_fall_back(monkeypatch):
    import anthropic

    class Messages:
        def __init__(self):
            self.calls = []

        def create(self, **kw):
            self.calls.append(kw)
            if "thinking" in kw and self.no_switch:
                raise anthropic.BadRequestError.__new__(anthropic.BadRequestError)
            if self.fail:
                raise anthropic.APIConnectionError.__new__(anthropic.APIConnectionError)
            block = type("Block", (), {"type": "text", "text": json.dumps({"queries": ["restic nightly backup"]})})
            return type("Response", (), {"stop_reason": self.stop, "content": [block]})

    class Client:
        def __init__(self):
            self.messages = Messages()
            self.messages.no_switch, self.messages.fail, self.messages.stop = False, False, "end_turn"

        def with_options(self, **kw):
            self.options = kw
            return self

    client = Client()
    monkeypatch.undo()                                    # the real _ask, on a stand-in client
    monkeypatch.setattr(rewrite, "_client", client)
    monkeypatch.setattr(rewrite, "_no_thinking_switch", False)
    monkeypatch.setenv("RECALL_REWRITE_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("RECALL_REWRITE_TIMEOUT", "0.8")
    assert rewrite.queries("did the backup run") == ["did the backup run", "restic nightly backup"]
    sent = client.messages.calls[0]
    assert sent["model"] == "claude-haiku-5-5" and sent["thinking"] == {"type": "disabled"} and client.options == {"timeout": 0.8}
    assert sent["output_config"]["format"]["schema"] == rewrite.SCHEMA and sent["output_config"]["effort"] == "low"

    client.messages.stop = "refusal"                      # a refusal is no answer: the plain way
    assert rewrite.queries("did the backup run") == ["did the backup run"]
    client.messages.stop, client.messages.fail = "end_turn", True
    assert rewrite.queries("did the backup run") == ["did the backup run"]     # an error or a timeout holds nothing up
    client.messages.fail, client.messages.no_switch = False, True
    assert rewrite.queries("did the backup run")[1] == "restic nightly backup" # a model that cannot switch thinking off
    assert rewrite._no_thinking_switch and "thinking" not in client.messages.calls[-1]
