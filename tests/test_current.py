import pytest

from recall import current, doctor, stale
from recall.stale import Note

FILE = '''
[[slot]]
job = "password manager"
value = "1Password"
was = ["Proton Pass"]
check = "echo 1Password"
expect = "1password"

[[slot]]
job = "main calendar"
value = "iCloud"
'''


def test_parse_reads_slots():
    slots = current.parse(FILE)
    assert [s.job for s in slots] == ["password manager", "main calendar"]
    assert slots[0].was == ("Proton Pass",) and slots[1].check == ""


@pytest.mark.parametrize("bad", ['[[slot]]\nvalue = "x"', '[[slot]]\njob = "a"\nvalue = "b"\ncheck = "true"', "not = [toml"])
def test_parse_refuses_broken_files(bad):
    with pytest.raises(current.Invalid):
        current.parse(bad)


def test_missing_file_is_no_slots(tmp_path):
    assert current.load(tmp_path / "none.toml") == []


def test_verify_matches_output_case_blind():
    slots = current.parse(FILE)
    results = current.verify(slots, run=lambda cmd: "1Password")
    assert [(r.slot.job, r.ok) for r in results] == [("password manager", True)]
    assert not current.verify(slots, run=lambda cmd: "Proton Pass")[0].ok


def test_verify_runs_real_commands():
    assert current.verify(current.parse(FILE))[0].ok


def test_summary_and_old_names():
    slots = current.parse(FILE)
    assert current.summary(slots) == "- password manager: 1Password (not Proton Pass)\n- main calendar: iCloud"
    assert current.old_names(slots) == [{"old": "Proton Pass", "new": "1Password", "by": "current", "auto": False}]


def test_doctor_fails_on_a_mismatch():
    slots = current.parse(FILE)
    bad = doctor.check_current(load=lambda: slots, verify=lambda s: current.verify(s, run=lambda c: "Bitwarden"))
    assert bad.failed and "password manager is not 1Password" in bad.detail
    good = doctor.check_current(load=lambda: slots, verify=lambda s: current.verify(s, run=lambda c: "1Password"))
    assert good.ok
    assert doctor.check_current(load=lambda: []) is None


def test_doctor_reports_a_broken_file():
    def broken():
        raise current.Invalid("slot 1 needs a job and a value")
    assert doctor.check_current(load=broken).failed


def test_old_names_from_the_file_are_listed_not_fixed(tmp_path):
    f = tmp_path / "a.md"
    f.write_text("- Secrets live in Proton Pass.\n")
    n = Note(f"file:{f}", "Claude memory: a.md", f.read_text(), ("memory-note",))
    flags = stale.name_flags([n], current.old_names(current.parse(FILE)))
    assert len(flags) == 1 and not flags[0].auto
    called = []
    assert stale.fix(None, [n], flags, lambda *a: called.append(a) or "{}", None) == []
    assert not called and f.read_text() == "- Secrets live in Proton Pass.\n"
