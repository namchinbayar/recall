"""The stack: one value per job in the database, with history, checks and the file copy."""

import copy
from datetime import datetime, timedelta, timezone

import pytest

from recall import current, db, doctor, stack, learn

T0 = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


def _match(doc: dict, query: dict) -> bool:
    for key, want in query.items():
        if isinstance(want, dict) and "$exists" in want:
            if (key in doc) != want["$exists"]:
                return False
        elif doc.get(key) != want:
            return False
    return True


class Cursor(list):
    def sort(self, keys):
        for key, way in reversed(keys):
            super().sort(key=lambda d: d.get(key, 0), reverse=way < 0)
        return self


class Fake:
    """Just the parts of a pymongo collection the stack uses."""

    def __init__(self):
        self.docs: dict[str, dict] = {}

    def find(self, query=None, projection=None):
        return Cursor(copy.deepcopy(d) for d in self.docs.values() if _match(d, query or {}))

    def find_one(self, query=None, sort=None):
        found = self.find(query)
        if sort:
            found.sort(sort)
        return found[0] if found else None

    def insert_one(self, doc):
        assert doc["_id"] not in self.docs
        self.docs[doc["_id"]] = copy.deepcopy(doc)

    def replace_one(self, query, doc):
        assert self.find_one(query)
        self.docs[doc["_id"]] = copy.deepcopy(doc)
        return type("R", (), {"modified_count": 1})()

    def update_one(self, query, update):
        doc = next((d for d in self.docs.values() if _match(d, query)), None)
        if doc is None:
            return type("R", (), {"modified_count": 0})()
        for key, value in update.get("$set", {}).items():
            doc[key] = copy.deepcopy(value)
        for key in update.get("$unset", {}):
            doc.pop(key, None)
        for key, value in update.get("$push", {}).items():
            doc[key] = copy.deepcopy(value["$each"]) + doc.get(key, [])
        return type("R", (), {"modified_count": 1})()

    def find_one_and_update(self, query, update, return_document):
        assert return_document is True      # pymongo's ReturnDocument.AFTER
        return copy.deepcopy(self.docs[query["_id"]]) if self.update_one(query, update).modified_count else None


@pytest.fixture
def col(monkeypatch, tmp_path):
    monkeypatch.setenv("RECALL_CURRENT_FILE", str(tmp_path / "none.toml"))
    fake = Fake()
    monkeypatch.setattr(db, "stack", lambda settings: fake)
    return fake


S = object()  # the settings are only handed to db.stack, which the fixture replaces


def test_a_new_job_is_added_with_what_it_replaced(col):
    it = stack.set_value(S, "Terminal", "Ghostty", "app", was=("WezTerm", "Rio"), now=T0)
    assert (it.id, it.job, it.value, it.was) == ("terminal", "Terminal", "Ghostty", ("WezTerm", "Rio"))
    assert [i.job for i in stack.items(S)] == ["Terminal"]


def test_changing_the_value_keeps_the_old_one_in_the_history(col):
    stack.set_value(S, "terminal", "WezTerm", "app", now=T0)
    it = stack.set_value(S, "terminal", "Ghostty", "assistant", now=T0 + timedelta(days=3))
    assert it.value == "Ghostty" and it.by == "assistant" and it.since == T0 + timedelta(days=3)
    assert [(c.value, c.since, c.until) for c in it.history] == [("WezTerm", T0, T0 + timedelta(days=3))]
    assert it.was == ("WezTerm",)


def test_a_new_spelling_is_not_a_change_of_tool(col):
    stack.set_value(S, "terminal", "ghostty", "app", now=T0)
    assert stack.set_value(S, "terminal", "Ghostty", "app", now=T0).history == []


def test_a_check_that_expected_the_old_value_follows_the_new_one(col):
    stack.set_value(S, "terminal", "WezTerm", "app", check="grep -i term binds.kdl", expect="wezterm", now=T0)
    it = stack.set_value(S, "terminal", "Ghostty", "app", now=T0)
    assert (it.check, it.expect) == ("grep -i term binds.kdl", "Ghostty")


def test_a_check_and_its_expect_go_together(col):
    with pytest.raises(ValueError):
        stack.set_value(S, "terminal", "Ghostty", "app", check="echo ghostty")
    stack.set_value(S, "terminal", "Ghostty", "app")
    with pytest.raises(ValueError):
        stack.set_value(S, "terminal", "Ghostty", "app", expect="ghostty")


def test_empty_or_long_fields_are_refused(col):
    for job, value in [("", "x"), ("terminal", " "), ("x" * 61, "y"), ("terminal", "y" * 121), ("!!!", "y")]:
        with pytest.raises(ValueError):
            stack.set_value(S, job, value, "app")


def test_changing_the_value_drops_the_last_result(col):
    stack.set_value(S, "terminal", "WezTerm", "app", check="echo wezterm", expect="WezTerm", now=T0)
    stack.record(S, [current.Result(current.Slot("terminal", "WezTerm", (), "echo wezterm", "WezTerm"), True, "wezterm")], T0)
    assert stack.get(S, "terminal").result["ok"] is True
    assert stack.set_value(S, "terminal", "Ghostty", "app", now=T0).result is None


def test_a_result_for_an_old_value_is_not_kept(col):
    stack.set_value(S, "terminal", "Ghostty", "app", check="echo x", expect="Ghostty", now=T0)
    stack.record(S, [current.Result(current.Slot("terminal", "WezTerm", (), "echo x", "WezTerm"), True, "x")], T0)
    assert stack.get(S, "terminal").result is None


def test_a_removed_job_is_hidden_but_its_names_stay_old(col):
    stack.set_value(S, "mail app", "Mailspring", "app", was=("Geary",), now=T0)
    assert stack.remove(S, "mail-app", "app", T0) is True
    assert stack.items(S) == [] and stack.get(S, "mail-app") is None
    assert stack.remove(S, "mail-app", "app", T0) is False
    assert {n["old"] for n in stack.old_names(S)} == {"Geary", "Mailspring"}


def test_adding_a_removed_job_again_keeps_its_past(col):
    stack.set_value(S, "mail app", "Geary", "app", now=T0)
    stack.remove(S, "mail-app", "app", T0)
    it = stack.set_value(S, "mail app", "Mailspring", "app", now=T0 + timedelta(days=1))
    assert it.was == ("Geary",)


def test_old_names_are_only_listed_never_auto_fixed(col):
    stack.set_value(S, "browser", "Brave", "app", was=("Chrome",))
    assert stack.old_names(S) == [{"old": "Chrome", "new": "Brave", "by": "current", "auto": False}]


def test_the_file_is_imported_once_and_written_back_as_a_copy(col, tmp_path, monkeypatch):
    path = tmp_path / "current.toml"
    path.write_text('[[slot]]\njob = "terminal"\nvalue = "Ghostty"\nwas = ["WezTerm"]\n'
                    'check = "echo ghostty"\nexpect = "ghostty"\n')
    monkeypatch.setenv("RECALL_CURRENT_FILE", str(path))
    check = doctor.check_current(S, verify=lambda slots: [current.Result(s, True, "ghostty") for s in slots])
    assert check.ok and "1 of 1" in check.detail
    it = stack.get(S, "terminal")
    assert it.was == ("WezTerm",) and it.result["ok"] is True
    copy_text = path.read_text()
    assert "written by `recall doctor`" in copy_text
    assert current.parse(copy_text) == [it.slot()]
    stack.set_value(S, "terminal", "Kitty", "app")
    doctor.check_current(S, verify=lambda slots: [current.Result(s, False, "ghostty") for s in slots])
    assert stack.import_slots(S, current.load()) == 0     # the copy never re-adds what the app changed
    assert current.load()[0].value == "Kitty"


def test_doctor_names_the_app_when_luna_disagrees(col, tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_CURRENT_FILE", str(tmp_path / "current.toml"))
    stack.set_value(S, "terminal", "Ghostty", "app", check="echo wezterm", expect="ghostty")
    check = doctor.check_current(S, verify=lambda slots: [current.Result(s, False, "wezterm") for s in slots])
    assert not check.ok and "the stack in the recall app" in check.detail
    assert stack.get(S, "terminal").result == {"ok": False, "output": "wezterm", "at": stack.get(S, "terminal").result["at"]}


def test_the_profile_reads_the_stack(col):
    assert learn.current_setup(S) is None      # empty stack, no file

    stack.set_value(S, "terminal", "Ghostty", "app", was=("WezTerm",))
    known = learn.current_setup(S)
    assert known.text == "- terminal: Ghostty (not WezTerm)" and "stack" in known.title


def test_public_shape_for_the_apps(col):
    stack.set_value(S, "terminal", "WezTerm", "app", now=T0)
    it = stack.set_value(S, "terminal", "Ghostty", "app", now=T0 + timedelta(hours=1)).public()
    assert it["id"] == "terminal" and it["was"] == ["WezTerm"]
    assert it["history"] == [{"value": "WezTerm", "since": T0.isoformat(), "until": (T0 + timedelta(hours=1)).isoformat(), "by": "app"}]
    assert it["result"] is None and it["since"] == (T0 + timedelta(hours=1)).isoformat()


def test_export_quotes_what_toml_needs():
    it = stack.Item("x", 'say "hi"', "a\\b")
    assert current.parse(stack.export([it]))[0] == current.Slot('say "hi"', "a\\b")


def test_removed_last_job_never_reappears_or_runs_from_the_copy(col):
    item = stack.set_value(S, "terminal", "Ghostty", "app", check="echo ghostty", expect="ghostty")
    current.path().write_text(stack.export([item]))
    stack.remove(S, item.id, "app")
    assert current.slots(S) == []
    assert learn.current_setup(S) is None
    ran = []
    assert doctor.check_current(S, verify=lambda slots: ran.extend(slots) or []) is None
    assert not ran and not current.load() and not stack.items(S)


def test_app_cannot_undo_a_concurrent_edit_or_delete(col):
    original = stack.set_value(S, "terminal", "Rio", "app", revision="new")
    latest = stack.set_value(S, "terminal", "Ghostty", "assistant")
    for revision in [original.revision, "new"]:
        with pytest.raises(stack.Conflict):
            stack.set_value(S, "terminal", "Rio", "app", group="desktop", revision=revision)
        assert not stack.remove(S, "terminal", "app", revision=revision)
    restored = stack.set_value(S, "terminal", latest.history[0].value, "app", revision=latest.revision)
    assert restored.value == "Rio" and restored.was == ("Ghostty",)
    assert stack.remove(S, "terminal", "app", revision=restored.revision)
    with pytest.raises(stack.Conflict):
        stack.set_value(S, "terminal", "Rio", "app", revision=restored.revision)


def test_version_guard_catches_write_between_read_and_update(col, monkeypatch):
    stack.set_value(S, "terminal", "Rio", "app")
    update = col.update_one

    def race(query, changes):
        col.docs["terminal"].update(value="Ghostty", revision="concurrent")
        return update(query, changes)

    monkeypatch.setattr(col, "update_one", race)
    with pytest.raises(stack.Conflict):
        stack.set_value(S, "terminal", "Other", "app")
    assert stack.get(S, "terminal").value == "Ghostty"


def test_an_edit_that_was_saved_is_not_reported_as_a_conflict(col, monkeypatch):
    stack.set_value(S, "terminal", "Rio", "app")
    update, read, saved = col.update_one, col.find_one, []

    def write(query, changes):
        saved.append(True)
        return update(query, changes)

    def read_later(*args, **kwargs):
        if saved:       # someone else's edit lands right after ours
            col.docs["terminal"].update(value="Kitty", revision="concurrent")
        return read(*args, **kwargs)

    monkeypatch.setattr(col, "update_one", write)
    monkeypatch.setattr(col, "find_one", read_later)
    assert stack.set_value(S, "terminal", "Ghostty", "app").value == "Ghostty"


def test_old_record_without_revision_upgrades_once(col):
    stack.set_value(S, "terminal", "Rio", "app")
    col.docs["terminal"].pop("revision")
    assert stack.get(S, "terminal").public()["revision"] == "0"
    assert stack.set_value(S, "terminal", "Rio", "app", group="apps", revision="0").revision != "0"
    with pytest.raises(stack.Conflict):
        stack.set_value(S, "terminal", "Other", "app", revision="0")


def test_local_approval_binds_exact_command_and_job(col, tmp_path):
    marker = tmp_path / "ran"
    command = f"touch {marker}\necho Ghostty"
    item = stack.set_value(S, "terminal", "Ghostty", "app", check=command, expect="ghostty")
    assert doctor.check_current(S).warn
    assert not marker.exists() and stack.get(S, item.id).status() == "approval"
    assert current.load()[0] == item.slot()
    current.approve(item.slot())
    assert not current.approved(current.Slot("editor", "Ghostty", check=command))
    assert doctor.check_current(S).ok and marker.exists()
    assert stack.get(S, item.id).status() == "ok"
    marker.unlink()
    stack.set_value(S, "terminal", "Ghostty", "app", check=command + " more")
    assert doctor.check_current(S).warn and not marker.exists()


def test_command_success_requires_matching_stdout_and_zero_exit():
    for cmd in ["echo ghostty >&2", "echo ghostty; exit 1", "echo ghostty >&2; exit 1"]:
        assert not current.verify([current.Slot("terminal", "Ghostty", check=cmd, expect="ghostty")])[0].ok


def test_overdue_and_changed_checks_never_look_verified(col):
    item = stack.set_value(S, "terminal", "Ghostty", "app", check="echo ghostty", expect="ghostty")
    result = current.Result(item.slot(), True, "ghostty")
    stack.record(S, [result], T0)
    assert stack.get(S, item.id).status(T0 + timedelta(minutes=30)) == "ok"
    assert stack.get(S, item.id).status(T0 + timedelta(minutes=31)) == "stale"
    stack.set_value(S, "terminal", "Ghostty", "app", expect="something else")
    stack.record(S, [result])
    assert stack.get(S, item.id).status() == "waiting"


def test_read_profile_always_replaces_snapshot_even_on_socket(col, monkeypatch):
    from recall import serve

    stored = Fake()
    stored.insert_one({"_id": "profile", "written": T0,
                      "text": f"About me\n\n**{learn.STACK_TITLE}**\n- terminal: Old"})
    monkeypatch.setattr(db, "state", lambda _: stored)
    stack.set_value(S, "terminal", "Rio", "app")
    assert serve.profile(S)["text"].endswith("terminal: Rio")
    stack.set_value(S, "terminal", "Ghostty", "assistant")
    profile = serve.profile(S)["text"]
    assert "terminal: Old" not in profile and "terminal: Ghostty" in profile
    stack.remove(S, "terminal", "app")
    assert serve.profile(S)["text"] == "About me"


def test_sensitive_stack_fields_cannot_enter_profile(col):
    with pytest.raises(ValueError, match="secret"):
        stack.set_value(S, "terminal", "sk-ant-api03-" + "x" * 50, "app")
    assert not stack.items(S)


def test_cli_review_defaults_to_no_write_and_restore_keeps_history(col, monkeypatch):
    from typer.testing import CliRunner
    from recall import cli, stale

    monkeypatch.setattr(cli.config, "load", lambda: S)
    stack.set_value(S, "terminal", "Rio", "app")
    stack.set_value(S, "terminal", "Ghostty", "app")
    runner = CliRunner()
    assert runner.invoke(cli.app, ["stack", "restore", "terminal"]).exit_code == 0
    assert stack.get(S, "terminal").was == ("Ghostty",)
    candidate = {"source": "memory:0123456789ab", "id": "one", "dismissed": False,
                 "change": "Ghostty → Rio", "text": "The terminal is Ghostty."}
    monkeypatch.setattr(stale, "conflicts", lambda _: [candidate])
    writes = []
    monkeypatch.setattr(stale, "resolve_conflict", lambda *args: writes.append(args))
    result = runner.invoke(cli.app, ["stack", "conflicts"])
    assert result.exit_code == 0 and candidate["text"] in result.output and not writes
    assert runner.invoke(cli.app, ["stack", "conflicts", "--review"], input="dismiss\n").exit_code == 0
    assert writes == [(S, "one", "dismiss", None)]


def test_cli_approval_does_not_accept_a_change_or_a_decline(col, monkeypatch):
    from typer.testing import CliRunner
    from recall import cli

    monkeypatch.setattr(cli.config, "load", lambda: S)
    item = stack.set_value(S, "terminal", "Rio", "app", check="echo Rio", expect="Rio")
    runner = CliRunner()
    args = ["stack", "approve", "terminal"]
    assert runner.invoke(cli.app, args, input="n\n").exit_code != 0
    assert not current.approved(item.slot())
    assert runner.invoke(cli.app, args, input="y\n").exit_code == 0
    assert current.approved(item.slot())
    edited = stack.set_value(S, "terminal", "Rio", "app", check="echo Rio2")
    assert not current.approved(edited.slot())
