"""The current setup: one value per job, kept in one file and checked against the machine.

Notes go stale because the same fact ("secrets are in 1Password") is written in many places and
only some are updated when it changes. This file (CURRENT_FILE, ~/.config/recall/current.toml by
default) is the one place that says what is used now. Each slot has:

- job and value: "password manager" = "1Password";
- was: what it replaced, so `recall stale` can find notes that still name an old one;
- check and expect (optional): a shell command whose output must contain expect, so the file
  cannot quietly disagree with the machine.

recall uses it three ways: `recall doctor` runs every check (a mismatch alerts like a failed
service), `recall stale` adds each `was` name to the names it looks for (listed, never rewritten:
a note may name an old app on purpose), and the profile every assistant reads ends with the
current values, word for word.
"""

from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CHECK_SECONDS = 10


def path() -> Path:
    return Path(os.path.expanduser(os.environ.get("RECALL_CURRENT_FILE", "~/.config/recall/current.toml")))


@dataclass(frozen=True)
class Slot:
    job: str
    value: str
    was: tuple[str, ...] = ()
    check: str = ""
    expect: str = ""


@dataclass
class Result:
    slot: Slot
    ok: bool
    output: str = field(default="")


class Invalid(Exception):
    pass


def parse(text: str) -> list[Slot]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Invalid(f"not valid TOML ({exc})") from exc
    slots = []
    for i, s in enumerate(data.get("slot") or [], 1):
        if not isinstance(s, dict) or not str(s.get("job", "")).strip() or not str(s.get("value", "")).strip():
            raise Invalid(f"slot {i} needs a job and a value")
        if bool(s.get("check")) != bool(s.get("expect")):
            raise Invalid(f"slot {s['job']!r}: check and expect go together")
        slots.append(Slot(str(s["job"]).strip(), str(s["value"]).strip(),
                          tuple(str(w).strip() for w in s.get("was") or [] if str(w).strip()),
                          str(s.get("check") or ""), str(s.get("expect") or "")))
    return slots


def load(where: Path | None = None) -> list[Slot]:
    """The slots, or [] when there is no file. Raises Invalid for a broken one."""
    where = where or path()
    return parse(where.read_text()) if where.is_file() else []


def run_check(command: str) -> str:
    try:
        out = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=CHECK_SECONDS)
    except subprocess.TimeoutExpired:
        return "(timed out)"
    return (out.stdout + out.stderr).strip()


def verify(slots: list[Slot], run=run_check) -> list[Result]:
    """Run each slot's check. Slots without one are left out."""
    return [Result(s, s.expect.lower() in (output := run(s.check)).lower(), output)
            for s in slots if s.check]


def summary(slots: list[Slot]) -> str:
    """The current values as lines, for the profile."""
    return "\n".join(f"- {s.job}: {s.value}" + (f" (not {', '.join(s.was)})" if s.was else "") for s in slots)


def old_names(slots: list[Slot]) -> list[dict]:
    """Entries for the stale sweep: every past name, listed but never rewritten automatically."""
    return [{"old": w, "new": s.value, "by": "current", "auto": False} for s in slots for w in s.was]
