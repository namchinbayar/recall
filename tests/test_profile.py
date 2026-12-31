"""The profile in sections: split at its headings, put together per request."""

from datetime import datetime, timezone

import pytest

from recall import learn, mcp_server, profile, serve

TEXT = """**Who they are**
- Sam, a designer in Lisbon. Address as Sam.

**How to work with them:** Short answers.
- No emoji.

**Machines and tools**
- A laptop called fern running Linux.

**Projects**
- atlas: a map app, in beta.
  Its tiles come from a self-hosted server.
- recall: memory server, live.

**Lately**
- Tuned recall search.
- Painted the fence."""

DOC = {"text": TEXT, "written": datetime(2026, 12, 1, 12, tzinfo=timezone.utc), "sources": 3}


def test_split_finds_the_five_sections_whatever_the_heading_style():
    assert list(profile.split(TEXT)) == list(profile.NAMES)
    assert profile.split(TEXT)["preferences"] == "Short answers.\n- No emoji."
    hashes = "Sam is a designer.\n\n## Who they are\n- In Lisbon.\n\n## Projects:\n- atlas"
    assert profile.split(hashes) == {"identity": "Sam is a designer.\n\n- In Lisbon.", "projects": "- atlas"}
    assert profile.split("Just a paragraph about Sam.") == {}


def test_the_whole_profile_keeps_every_section_in_order():
    whole = profile.assemble(TEXT)
    assert [line for line in whole.splitlines() if line.startswith("**")] == [
        "**Who they are**", "**How to work with them**", "**Machines and tools**", "**Projects**", "**Lately**"]
    assert "atlas" in whole and "Painted the fence" in whole


def test_a_project_narrows_projects_and_lately_to_it():
    text = profile.assemble(TEXT, project="Recall")
    assert "recall: memory server" in text and "atlas" not in text and "tiles" not in text
    assert "Tuned recall search" in text and "fence" not in text
    assert "fern" in text                                          # the other sections are untouched
    assert "atlas" in profile.assemble(TEXT, project="nothing-by-this-name")    # no match: the list stays whole


def test_a_bullets_following_lines_come_with_it():
    text = profile.assemble(TEXT, ["projects"], project="atlas")
    assert text == "**Projects**\n- atlas: a map app, in beta.\n  Its tiles come from a self-hosted server."


def test_compact_is_who_and_how_with_the_projects_line_when_one_is_named():
    text = profile.assemble(TEXT, compact=True)
    assert "Address as Sam" in text and "No emoji" in text and "fern" not in text and "Projects" not in text
    assert "recall: memory server" in profile.assemble(TEXT, compact=True, project="recall")
    assert "Projects" not in profile.assemble(TEXT, compact=True, project="nothing-by-this-name")
    long = TEXT.replace("- No emoji.", "- No emoji.\n" + "\n".join(f"- Rule number {i} about working." for i in range(60)))
    assert len(profile.assemble(long, compact=True)) <= profile.COMPACT_CHARS + 2


def test_sections_are_chosen_by_name_and_an_unknown_one_is_refused():
    assert profile.assemble(TEXT, ["stack"]) == "**Machines and tools**\n- A laptop called fern running Linux."
    with pytest.raises(ValueError, match="unknown profile section"):
        profile.assemble(TEXT, ["hobbies"])


def test_a_profile_without_headings_comes_back_whole():
    assert profile.assemble("Sam is a designer.", ["stack"], project="x") == "Sam is a designer."
    assert profile.assemble("x" * 2000, compact=True) == "x" * profile.COMPACT_CHARS + "…"


def test_serve_hands_over_the_part_asked_for():
    whole = serve.profile(None, lambda s: DOC)
    assert whole["text"] == TEXT
    part = serve.profile(None, lambda s: DOC, sections=["stack"])
    assert part == {"ok": True, "text": "**Machines and tools**\n- A laptop called fern running Linux.", "written": whole["written"]}
    assert serve.profile(None, lambda s: DOC, sections=["hobbies"])["ok"] is False
    assert serve.profile(None, lambda s: None, compact=True) == {"ok": True, "text": ""}


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(learn, "profile", lambda settings: DOC)
    monkeypatch.setattr(mcp_server, "_settings", lambda: None)
    monkeypatch.setattr(mcp_server, "_introduced_at", {})
    monkeypatch.delenv("RECALL_PROFILE_WITH_SEARCH", raising=False)


def test_the_first_search_brings_the_compact_profile_once(known):
    first = mcp_server.introduction()
    assert "Who you are helping" in first and "Address as Sam" in first and "fern" not in first
    assert mcp_server.introduction() == ""                         # the conversation already has it


def test_asking_for_the_profile_counts_as_having_it(known):
    assert "fern" in mcp_server.profile()
    assert mcp_server.introduction() == ""


def test_the_introduction_can_be_turned_off_and_never_breaks_a_search(known, monkeypatch):
    monkeypatch.setenv("RECALL_PROFILE_WITH_SEARCH", "0")
    assert mcp_server.introduction() == ""
    monkeypatch.delenv("RECALL_PROFILE_WITH_SEARCH")
    monkeypatch.setattr(learn, "profile", lambda settings: 1 / 0)
    assert mcp_server.introduction() == ""


def test_a_member_and_a_room_key_get_no_introduction(known, monkeypatch):
    monkeypatch.setattr(mcp_server, "member", lambda: object())
    assert mcp_server.introduction() == ""
    monkeypatch.setattr(mcp_server, "member", lambda: None)
    key = type("Access", (), {"claims": {"rooms": ["claude"]}, "client_id": "k", "subject": None})()
    monkeypatch.setattr(mcp_server, "get_access_token", lambda: key)
    assert mcp_server.introduction() == ""


def test_the_profile_tool_takes_sections_and_a_project(known):
    out = mcp_server.profile(sections=["projects"], project="atlas")
    assert out.startswith("(written 2026-12-01 12:00 UTC from 3 notes and memories)")
    assert "atlas" in out and "recall: memory" not in out


def test_compact_keeps_the_only_project_when_it_is_the_one_asked_for():
    text = "**Who they are**\n- Sam.\n\n**Projects**\n- recall: a memory server."
    assert "recall: a memory server" in profile.assemble(text, project="recall", compact=True)
    assert "Projects" not in profile.assemble(text, project="other", compact=True)


def test_compact_cuts_inside_a_long_first_fact_rather_than_leaving_a_bare_heading():
    text = "**Who they are**\n- " + "word " * 400
    out = profile.assemble(text, compact=True)
    assert out.startswith("**Who they are**\n- word word") and out.endswith("…")
    assert len(out) <= profile.COMPACT_CHARS + 1
