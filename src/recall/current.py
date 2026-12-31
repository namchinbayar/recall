"""Local stack copy and approved checks for this machine.

The database owns the current values. The TOML file is a migration input and a
fallback for reading values. Approval fingerprints live separately on this machine.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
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
    pending: bool = False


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


def write_local(where: Path, text: str) -> None:
    """Replace a local file atomically, with owner-only permissions."""
    where.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=where.parent, mode="w", delete_on_close=False) as f:
        f.write(text)
        f.flush()
        os.replace(f.name, where)


def _approval(slot: Slot) -> Path:
    from .stack import slug

    return path().with_suffix(".approvals") / slug(slot.job)


def _digest(slot: Slot) -> str:
    return hashlib.sha256(slot.check.encode()).hexdigest()


def approve(slot: Slot) -> None:
    """Only called locally, after the user reviews the exact command."""
    if not slot.check:
        raise ValueError("this job has no check")
    write_local(_approval(slot), _digest(slot))


def approved(slot: Slot) -> bool:
    try:
        return _approval(slot).read_text() == _digest(slot)
    except (OSError, UnicodeError):
        return False


def run_check(command: str) -> str:
    out = subprocess.run(command, shell=True, capture_output=True, text=True, errors="replace",
                         timeout=CHECK_SECONDS, check=True)
    return out.stdout.strip()


def verify(slots: list[Slot], run=run_check) -> list[Result]:
    """Match only successful stdout. The doctor gates commands before calling this runner."""
    from .sync import find_secret

    results = []
    for s in slots:
        if not s.check:
            continue
        try:
            output = run(s.check)
            ok = s.expect.lower() in output.lower()
        except subprocess.TimeoutExpired:
            ok, output = False, "(timed out)"
        except subprocess.CalledProcessError as exc:
            ok, output = False, f"(exit {exc.returncode})"
        except (OSError, ValueError):
            ok, output = False, "(could not start check)"
        results.append(Result(s, ok, "(output withheld)" if find_secret(output) else output))
    return results


def verify_local(slots: list[Slot]) -> list[Result]:
    results = []
    for slot in slots:
        if slot.check and not approved(slot):
            results.append(Result(slot, False, "Needs local approval", pending=True))
        elif slot.check:
            results.extend(verify([slot]))
    return results


def summary(slots: list[Slot]) -> str:
    """The current values as lines, for the profile."""
    return "\n".join(f"- {s.job}: {s.value}" + (f" (not {', '.join(s.was)})" if s.was else "") for s in slots)


def slots(settings) -> list[Slot]:
    """What is used now: the stack in the database, or the file before the first import or when the
    database cannot be reached. Raises Invalid only for a broken file."""
    from . import stack

    try:
        found = stack.items(settings)
        if found or stack.initialized(settings):
            return [i.slot() for i in found]
    except Exception:
        pass
    return load()


def old_names(slots: list[Slot]) -> list[dict]:
    """Entries for the stale sweep: every past name, listed but never rewritten automatically."""
    return [{"old": w, "new": s.value, "by": "current", "auto": False} for s in slots for w in s.was]
