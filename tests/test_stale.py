import json
from datetime import datetime, timezone

from recall import stale
from recall.stale import Flag, Note


def note(text, source="file:/x/a.md", title="Claude memory: a.md", tags=("memory-note",)):
    return Note(source, title, text, tags)


def test_gone_paths_and_units_are_flagged():
    n = note("- Secrets come from `~/.config/pushover/env`.\n- Runs as rosec.service at login.")
    flags = stale.gone_flags([n], exists=lambda p: False, units={"other.service"})
    assert {(f.kind, f.thing) for f in flags} == {("path", "~/.config/pushover/env"), ("unit", "rosec.service")}


def test_existing_things_and_past_lines_are_not_flagged():
    n = note("- Uses ~/here.\n- ~/old-thing was removed on 2026-11-29.\n- Template ~/logs/YYYY-MM-DD.md\n- see <path>")
    assert stale.gone_flags([n], exists=lambda p: p == "~/here", units=None) == []


def test_history_notes_are_skipped():
    n = note('---\ndescription: "HISTORY (retired 2026-11-29): rosec"\n---\nRuns ~/gone and rosec.service')
    assert stale.gone_flags([n], exists=lambda p: False, units=set()) == []


def test_units_unchecked_when_systemctl_cannot_answer():
    assert stale.gone_flags([note("Runs x.service")], exists=lambda p: True, units=None) == []


def test_old_names_are_found_but_not_beside_the_new_one():
    notes = [note("- git signs through the Proton Pass agent."),
             note("- Moved from Proton Pass to 1Password.", source="file:/x/b.md"),
             note("- Uses Proton Pass and 1Password together.", source="file:/x/c.md"),
             note("Proton Pass replaced by 1Password", source="memory:new")]
    flags = stale.name_flags(notes, [{"old": "Proton Pass", "new": "1Password", "by": "memory:new"}])
    assert [f.source for f in flags] == ["file:/x/a.md"]
    assert "Proton Pass -> 1Password" in flags[0].item()


def test_name_match_is_a_whole_name():
    flags = stale.name_flags([note("Run dmail-sync here, not dmail2.")], [{"old": "dmail", "new": "Himalaya"}])
    assert flags == []


def test_name_pairs_keep_only_names_the_old_fact_holds():
    reply = {"pairs": [{"old": "Proton Pass", "new": "1Password"},       # kept
                       {"old": "Bitwarden", "new": "1Password"},         # not in the old fact
                       {"old": "beam 1.0.0", "new": "beam 1.1.0"},       # a version
                       {"old": "Dux's settings", "new": "config.kdl"},   # a description
                       {"old": "orbit agent", "new": "orbit"}]}           # the new name inside the old
    pairs = stale.name_pairs("Secrets in Proton Pass; beam 1.0.0; Dux's settings; orbit agent",
                             "Secrets in 1Password", lambda *a: json.dumps(reply))
    assert pairs == [("Proton Pass", "1Password")]


def test_name_pairs_survive_a_bad_reply():
    assert stale.name_pairs("a", "b", lambda *a: "not json") == []


def test_render_lists_items_under_still_open():
    flags = [Flag("s", "Claude memory: a.md", "~/gone", "path", "", "line")]
    text = stale.render(flags)
    assert "## Still open\n- a.md names the path ~/gone, which no longer exists on this machine" in text
    assert "## Still open" not in stale.render([])


def test_item_text_is_stable():
    f = Flag("s", "Claude memory: a.md", "Proton Pass", "name", "Proton Pass -> 1Password", "x")
    assert f.item() == Flag("s", "Claude memory: a.md", "Proton Pass", "name", "Proton Pass -> 1Password", "y").item()


def test_invented_paths_and_settings_are_refused():
    assert stale.invented("Env in `~/old/env`", "Env in `~/new/env`", "", exists=lambda p: False)
    assert not stale.invented("Env in `~/old/env`", "Env in `~/new/env`", "", exists=lambda p: True)
    assert stale.invented("Set FOO_BAR=1", "Set BAZ_QUX=1", "", exists=lambda p: True)
    assert not stale.invented("Set FOO_BAR=1", "Set BAZ_QUX=1", "FOO_BAR -> BAZ_QUX", exists=lambda p: True)
    assert stale.invented("~/x went away", "~/x went away on 2026-12-17", "", exists=lambda p: True)
    assert not stale.invented("~/x (2026-11-02)", "~/x is gone (2026-11-02)", "", exists=lambda p: True)


def test_dated_state_counts_as_history():
    n = note("**Steps (as of 2026-11-25):** delete items in Proton Pass\n- ~/x went to the Trash")
    assert stale.gone_flags([n], exists=lambda p: False, units=None) == []
    assert stale.name_flags([n], [{"old": "Proton Pass", "new": "1Password"}]) == []


def _fixable(tmp_path, text):
    f = tmp_path / "a.md"
    f.write_text(text)
    return Note(f"file:{f}", "Claude memory: a.md", text, ("memory-note",)), f


def test_fix_rewrites_only_flagged_lines_and_can_be_undone(tmp_path):
    text = "# A\n- git signs through the Proton Pass agent.\n- keep me\n"
    n, path = _fixable(tmp_path, text)
    flag = Flag(n.source, n.title, "Proton Pass", "name", "Proton Pass -> 1Password", "- git signs through the Proton Pass agent.")
    reply = {"edits": [{"line": "- git signs through the Proton Pass agent.", "new": "- git signs through the 1Password agent."},
                       {"line": "- keep me", "new": "- changed"}]}         # not flagged: refused
    edits = stale.propose_fix(n, [flag], lambda *a: json.dumps(reply), "2026-12-17")
    assert edits == [("- git signs through the Proton Pass agent.", "- git signs through the 1Password agent.")]
    entry = stale.apply_fix(n, edits, datetime(2026, 12, 17, tzinfo=timezone.utc), root=tmp_path / "kept")
    assert path.read_text() == "# A\n- git signs through the 1Password agent.\n- keep me\n"
    assert (tmp_path / "kept" / entry["id"] / "a.md").read_text() == text


def test_fix_refuses_an_edit_that_is_still_stale(tmp_path):
    n, _ = _fixable(tmp_path, "- Uses Proton Pass.\n")
    flag = Flag(n.source, n.title, "Proton Pass", "name", "Proton Pass -> 1Password", "- Uses Proton Pass.")
    reply = {"edits": [{"line": "- Uses Proton Pass.", "new": "- Uses Proton Pass daily."}]}
    assert stale.propose_fix(n, [flag], lambda *a: json.dumps(reply), "2026-12-17") == []


def test_only_memory_files_are_fixable(tmp_path):
    n, _ = _fixable(tmp_path, "x")
    assert stale.fixable(n)
    assert not stale.fixable(Note("memory:abc", "t", "x", ("memory",)))
    assert not stale.fixable(Note(n.source, n.title, "x", ("notes",)))


def test_read_notes_rejoins_and_skips_its_own_note():
    rows = [{"source": "file:/a", "title": "A", "text": "one", "chunk_index": 0, "tags": ["memory-note"]},
            {"source": stale.STALE_SOURCE, "title": "S", "text": "x", "chunk_index": 0, "tags": ["recall-check"]}]
    assert [n.source for n in stale.read_notes(rows)] == ["file:/a"]


def test_a_dated_record_may_name_the_old_thing():
    names = [{"old": "Hyprland", "new": "niri"}]
    assert stale.name_flags([note("On 2026-10-17 Claude ran hyprctl in Hyprland.")], names) == []
    assert len(stale.name_flags([note("Since 2026-10-17 the desktop is Hyprland.")], names)) == 1
