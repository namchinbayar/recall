"""Stale notes: memory that still names what is gone.

A memory note records how things were on the day it was written. When the setup changes
("moved back to 1Password"), `recall learn` retires the memory the change contradicts, but only
memories (`memory:*`) can be retired, and only the few closest to the new fact are looked at. A
synced note that says the old thing, or a fact about something next to it (git signing, a mail
forwarder), keeps saying it, and every assistant that reads it is told the old setup.

`recall stale` looks for that in two ways, both over memory notes and memories (session notes
are records of their day and are expected to name what was true then):

1. Gone from this machine. A note names a path (`~/...`, `/etc/...`) or a systemd unit (`x.service`)
   that does not exist on this machine. No model; the check needs the machine the notes are
   about, so it runs where `recall learn` runs.
2. Old names. Each memory retired since the last run is shown with the fact that replaced it to a
   small model, which names what was renamed or replaced ("Proton Pass" -> "1Password"). Each
   old name is then looked for, word for word, in every note for SWEEP_DAYS.

A line that already speaks of the past ("removed", "was", "before", "moved") is not flagged, nor
a line that names the old and the new together, nor a note whose description says HISTORY or
REMOVED.

What it finds is written as one note (STALE_SOURCE, tagged `session-note`) whose "## Still
open" list holds one item per stale mention, so `catch_up`, `open_items` and the app's Open page
show it with the other loose ends, and an item goes away by itself once the note is fixed. The
notes themselves are changed only by the fix below, and only memory files.

3. Fix. Each assistant memory file (tag `memory-note`) with a stale mention is shown to the model
   with its stale lines and what replaced each thing; it rewrites only those lines, to the new name
   or to say plainly the thing is gone. Code takes an edit only for a line that was flagged, that
   is in the file exactly once, whose new text no longer reads as stale and holds no secret. The
   file as it was is kept under FIX_DIR, each change is logged (`recall stale --fixes`), and
   `recall stale --undo <id>` puts a file back. `recall sync` then stores the fixed note.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db, ingest
from .config import Settings

STALE_SOURCE = "stale:notes"
STALE_TITLE = "Stale notes found by recall"
STALE_TAGS = ["session-note", "recall-check"]
STATE_KEY = "stale"
EVERY = timedelta(hours=1)      # how often the learn loop runs it
SWEEP_DAYS = 90                 # an old name is looked for this long after its memory was retired
FIRST_DAYS = 30                 # the first run reads retirements this far back
MAX_ITEMS = 40                  # items in the note; the rest are counted
MAX_NAMES = 5                   # old names one retirement may give
NOTE_TAGS = ("memory-note", "memory")

PATH = re.compile(r"(?<![\w/.~-])(~/[^\s`'\"),;:\]>|]+|/(?:home|etc|opt|usr|var|srv)/[^\s`'\"),;:\]>|]+)")
UNIT = re.compile(r"(?<![\w/.@-])([a-z0-9][\w.-]*\.(?:service|timer|socket))\b")
PAST = re.compile(
    r"\b(removed|trashed|deleted|retired|was|were|old|former(ly)?|previously|before|earlier|gone|no longer|"
    r"replaced|dropped|history|uninstalled|backups?|cop(y|ies)|instead|not|never|disabled|moved|switched|"
    r"migrat\w*|renamed|until|used to|legacy|went to|as of \d{4}|trash)\b", re.I)
HISTORIC = re.compile(r"^description:\s*\"?(HISTORY|REMOVED|RETIRED)|\b(was )?(fully )?removed on \d{4}-\d\d-\d\d", re.I | re.M)
VAGUE = re.compile(r"\d+\.\d+|'s\b|\(|^(the|a|an) ", re.I)   # versions, descriptions, asides
PLACEHOLDER = re.compile(r"[<>*{}…$%]|YYYY|XXXX|\.tmp$|/Downloads/")


@dataclass(frozen=True)
class Note:
    source: str
    title: str
    text: str
    tags: tuple[str, ...] = ()

    @property
    def historic(self) -> bool:
        return bool(HISTORIC.search(self.text[:600]))

    @property
    def path(self) -> Path | None:
        return Path(self.source[5:]) if self.source.startswith("file:") else None


@dataclass(frozen=True)
class Flag:
    source: str
    title: str
    thing: str          # the path, unit or old name
    kind: str           # path | unit | name
    why: str            # for a name: what replaced it
    line: str
    auto: bool = True   # may the fix rewrite it (names from the current-setup file are only listed)

    def item(self) -> str:
        """The open item. Kept free of dates and counts so the same mention keeps the same id."""
        name = self.title.split(": ", 1)[-1]
        if self.kind == "name":
            return f"{name} still names {self.thing}, which was replaced: {self.why}"
        what = "path" if self.kind == "path" else "unit"
        return f"{name} names the {what} {self.thing}, which no longer exists on this machine"


# ----- reading -------------------------------------------------------------------

def read_notes(rows: list[dict]) -> list[Note]:
    """Notes from their chunk rows (memory notes come in several chunks; memories in one)."""
    from .openitems import rejoin

    by: dict[str, list[dict]] = {}
    for r in rows:
        if {"room", "vault", "recall-check"}.intersection(r.get("tags") or []):
            continue
        by.setdefault(r["source"], []).append(r)
    out = []
    for source, parts in sorted(by.items()):
        parts.sort(key=lambda r: r.get("chunk_index", 0))
        out.append(Note(source, parts[0].get("title") or source, rejoin([p.get("text", "") for p in parts]),
                        tuple(parts[0].get("tags") or ())))
    return out


def load_notes(settings: Settings) -> list[Note]:
    rows = db.chunks(settings).find({"tags": {"$in": list(NOTE_TAGS)}},
                                    {"_id": 0, "source": 1, "title": 1, "text": 1, "chunk_index": 1, "tags": 1})
    return read_notes(list(rows))


def system_units() -> set[str] | None:
    """Every unit file systemd knows, system and user. None when systemctl cannot answer."""
    found: set[str] = set()
    for scope in ([], ["--user"]):
        try:
            out = subprocess.run(["systemctl", *scope, "list-unit-files", "--no-legend", "--plain"],
                                 capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode:
            return None
        found |= {line.split()[0] for line in out.stdout.splitlines() if line.strip()}
    return found


# ----- 1. gone from this machine ----------------------------------------------------------

def _current_lines(note: Note):
    """The lines of a note that speak of the present."""
    if note.historic:
        return
    for line in note.text.splitlines():
        if line.strip() and not PAST.search(line):
            yield line


def gone_flags(notes: list[Note], exists: Callable[[str], bool] | None = None,
               units: set[str] | None = None) -> list[Flag]:
    """Paths and units a note names that this machine does not have. units None: units unchecked."""
    exists = exists or (lambda p: os.path.lexists(os.path.expanduser(p)))
    flags: dict[tuple, Flag] = {}
    for note in notes:
        for line in _current_lines(note):
            for p in PATH.findall(line):
                p = p.rstrip(".")
                if not PLACEHOLDER.search(p) and not exists(p):
                    flags.setdefault((note.source, p), Flag(note.source, note.title, p, "path", "", line.strip()))
            if units is None:
                continue
            for u in UNIT.findall(line):
                if u not in units and not u.endswith("@.service"):
                    flags.setdefault((note.source, u), Flag(note.source, note.title, u, "unit", "", line.strip()))
    return list(flags.values())


# ----- 2. old names ----------------------------------------------------------------

NAMES_SYSTEM = """A memory about a person's setup was retired because a newer fact replaced it. \
Name what the newer fact made outdated: each product, app, service, command, file path, host or \
account that the OLD fact names and the NEW fact replaces, paired with what replaced it.

Only pairs where another note that still names the old thing would now be wrong. Copy each old \
name exactly as the OLD fact writes it, and keep it specific ("Proton Pass", "recall-pass-run", \
"~/.config/pushover/env"), never a common word ("calendar", "keyring") and never a description \
("closing the app", "Dux's settings"): a name of at most four words. Leave out version numbers and \
version bumps. When the new fact only rewords, corrects a detail, or adds to the old one, return no \
pairs. At most five."""

NAMES_SCHEMA = {
    "type": "object",
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object",
        "properties": {"old": {"type": "string"}, "new": {"type": "string"}},
        "required": ["old", "new"], "additionalProperties": False}}},
    "required": ["pairs"], "additionalProperties": False,
}


def name_pairs(old: str, new: str, ask: Callable[[str, str, dict | None], str]) -> list[tuple[str, str]]:
    """(old name, new name) pairs from one retirement. Code keeps only an old name the old fact
    really contains and the new fact does not, 3 to 60 characters."""
    try:
        rows = json.loads(ask(NAMES_SYSTEM, f"<old>\n{old}\n</old>\n\n<new>\n{new}\n</new>", NAMES_SCHEMA))["pairs"]
    except (ValueError, TypeError, KeyError):
        return []
    out: list[tuple[str, str]] = []
    for r in rows[:MAX_NAMES]:
        o, n = " ".join(str(r.get("old", "")).split()), " ".join(str(r.get("new", "")).split())
        if VAGUE.search(o) or len(o.split()) > 4:
            continue
        if n and (n.lower() in o.lower() or o.lower() in n.lower()):
            continue
        if 3 <= len(o) <= 60 and o.lower() in old.lower() and o.lower() not in new.lower():
            out.append((o, n))
    return out


DATED = re.compile(r"\b\d{4}-\d\d-\d\d\b")
STILL = re.compile(r"\b(since|now|currently|today|still)\b", re.I)


def _stack_names(settings) -> list[dict]:
    """Every earlier value in the stack (or in the old file, when the stack is empty)."""
    from . import current, stack

    try:
        found = stack.old_names(settings)
        if found or stack.initialized(settings):
            return found
    except Exception:
        pass
    return current.old_names(current.load())


def _dated_record(line: str) -> bool:
    """A line that tells what happened on a day ("On 2026-10-17 Claude ran hyprctl") rightly names
    what was used then. A date with "since" or "now" states the present, and is still read."""
    return bool(DATED.search(line)) and not STILL.search(line)


def _mentions(name: str) -> re.Pattern:
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.I)


def name_flags(notes: list[Note], names: list[dict]) -> list[Flag]:
    """Notes whose present-tense lines still use an old name. A line naming the new one too
    describes the change and is left alone; so is the memory that made the change."""
    flags: dict[tuple, Flag] = {}
    for entry in names:
        old, new = _mentions(entry["old"]), entry.get("new") or ""
        for note in notes:
            if note.source == entry.get("by"):
                continue
            for line in _current_lines(note):
                if _dated_record(line):
                    continue
                if old.search(line) and not (new and new.lower() in line.lower()):
                    why = f"{entry['old']} -> {new}" if new else entry.get("because", "")[:160]
                    flags.setdefault((note.source, entry["old"].lower()),
                                     Flag(note.source, note.title, entry["old"], "name", why, line.strip(),
                                          entry.get("auto", True)))
    return list(flags.values())


def conflict_id(flag: Flag, text: str) -> str:
    """A dismissal applies only to these words and this specific replacement."""
    key = [flag.source, text, flag.thing.lower(), flag.why]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def conflicts(settings: Settings) -> list[dict]:
    """Live, private memory candidates only. Never edit a synced file from the app."""
    from . import stack, sync
    from .agent import memory

    names = stack.old_names(settings)
    if not names:
        return []
    rows = db.chunks(settings).find(
        {"tags": {"$all": ["memory"], "$nin": ["vault", "room", "recall-check"]}},
        {"_id": 0, "source": 1, "tags": 1, "text": 1, "chunk_index": 1})
    notes = [n for n in read_notes(list(rows)) if memory.MEMORY_ID.fullmatch(n.source)
             and "memory" in n.tags and not any(t.startswith("room:") for t in n.tags)
             and not sync.find_secret(n.text)]
    texts = {n.source: n.text for n in notes}
    dismissed = set((db.state(settings).find_one({"_id": "stack-dismissed"}) or {}).get("ids", []))
    out = []
    for flag in name_flags(notes, names):
        text = texts[flag.source]
        ident = conflict_id(flag, text)
        out.append({"id": ident, "source": flag.source, "text": text, "old": flag.thing,
                    "change": flag.why.replace(" -> ", " → ") or f"{flag.thing} was removed", "dismissed": ident in dismissed})
    return out


def resolve_conflict(settings: Settings, ident: str, action: str, fact: str | None) -> dict:
    from . import stack
    from .agent import memory

    candidate = next((c for c in conflicts(settings) if c["id"] == ident), None)
    if not candidate or candidate["dismissed"] != (action == "reopen"):
        raise stack.Conflict()
    source = candidate["source"]
    if action == "correct":
        if not fact or not fact.strip() or fact.strip() == candidate["text"].strip():
            raise ValueError("Enter a changed memory.")
        memory.remember(settings, fact, replaces=source)
    elif action == "historical":
        if not memory.retire(settings, source, "Kept as history from the stack inbox"):
            raise stack.Conflict()
    elif action in ("dismiss", "reopen"):
        op = "$addToSet" if action == "dismiss" else "$pull"
        db.state(settings).update_one({"_id": "stack-dismissed"}, {op: {"ids": ident}}, upsert=True)
    else:
        raise ValueError("Unknown review action.")
    return {"resolved": ident}


def retirements(settings: Settings, since: datetime) -> list[dict]:
    """Memories retired since then, each with the text of the memory that replaced it."""
    rows = list(db.retired(settings).find({"retired.at": {"$gt": since}, "chunk_index": 0},
                                          {"_id": 0, "source": 1, "text": 1, "retired": 1}))
    for r in rows:
        by = (r.get("retired") or {}).get("by")
        newer = db.chunks(settings).find_one({"source": by}, {"text": 1}) if by else None
        r["newer"] = (newer or {}).get("text") or (r.get("retired") or {}).get("why") or ""
    return rows


# ----- 3. fix ---------------------------------------------------------------------

FIX_DIR = Path.home() / ".local/state/recall/stale-fixes"
MAX_FIX_FILES = 10      # files one run may change

FIX_SYSTEM = """You keep an assistant's memory notes about a person's computer and accounts up to date. \
Some lines of the note below name something that is gone or was replaced. Rewrite only those lines.

For each line: when the replacement is given, put it in place of the old name and keep the rest of \
the line true (drop details that only applied to the old thing). When something is just gone, say so \
in the line in plain words ("no longer exists", "was removed"); never add a date the line does not already have. \
Keep the line's markdown (bullet, bold, backticks). Never invent paths, commands or settings. If you \
cannot fix a line honestly, leave it out of your answer."""

FIX_SCHEMA = {
    "type": "object",
    "properties": {"edits": {"type": "array", "items": {
        "type": "object",
        "properties": {"line": {"type": "string"}, "new": {"type": "string"}},
        "required": ["line", "new"], "additionalProperties": False}}},
    "required": ["edits"], "additionalProperties": False,
}


def fixable(note: Note) -> bool:
    return "memory-note" in note.tags and bool(note.path) and note.path.is_file()


def _problem(f: Flag) -> str:
    if f.kind == "name":
        return f"names {f.thing}; replaced: {f.why}"
    return f"names {f.thing}, which no longer exists on this computer"


SETTING = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")
DATE = re.compile(r"\b\d{4}-\d\d-\d\d\b")


def invented(old: str, new: str, why: str, exists: Callable[[str], bool] | None = None) -> bool:
    """Whether an edit brings in a path that does not exist, or a setting name that neither the
    old line nor what replaced it gives: the model may only use what it was told or what is there."""
    exists = exists or (lambda p: os.path.lexists(os.path.expanduser(p)))
    told = f"{old} {why}"
    if any(p.rstrip(".") not in told and not exists(p.rstrip(".")) for p in PATH.findall(new)):
        return True
    return any(s not in told for s in SETTING.findall(new) + DATE.findall(new))


def propose_fix(note: Note, flags: list[Flag], ask: Callable[[str, str, dict | None], str], today: str) -> list[tuple[str, str]]:
    """(old line, new line) edits the code accepts for one file."""
    text = note.path.read_text()
    lines = text.splitlines()
    by_line: dict[str, list[Flag]] = {}
    for f in flags:
        by_line.setdefault(f.line, []).append(f)
    stale = "\n".join(f"- line: {line}\n  problem: " + "; ".join(_problem(f) for f in fs) for line, fs in by_line.items())
    try:
        rows = json.loads(ask(FIX_SYSTEM, f"<note>\n{text}\n</note>\n\n<stale_lines>\n{stale}\n</stale_lines>",
                              FIX_SCHEMA))["edits"]
    except (ValueError, TypeError, KeyError):
        return []
    from . import sync

    out = []
    for r in rows:
        old, new = str(r.get("line", "")).strip(), str(r.get("new", "")).rstrip()
        if old not in by_line or not new.strip() or new.strip() == old:
            continue
        matches = [line for line in lines if line.strip() == old]
        if len(matches) != 1 or "\n" in new or len(new) > 3 * len(old) + 200 or sync.find_secret(new):
            continue
        fs = by_line[old]
        still = any(f.kind == "name" and _mentions(f.thing).search(new) and not PAST.search(new)
                    and not (f.why.split(" -> ")[-1].lower() in new.lower()) for f in fs)
        gone = any(f.kind != "name" and f.thing in new and not PAST.search(new) for f in fs)
        if still or gone or invented(old, new, " ".join(f.why for f in fs)):
            continue
        indent = matches[0][: len(matches[0]) - len(matches[0].lstrip())]
        out.append((matches[0], indent + new.lstrip()))
    return out


def apply_fix(note: Note, edits: list[tuple[str, str]], now: datetime, root: Path = FIX_DIR) -> dict | None:
    """Write the edits, keeping the file as it was. Returns the log entry."""
    if not edits:
        return None
    original = note.path.read_text()
    lines = original.splitlines(keepends=True)
    for old, new in edits:
        i = next(i for i, line in enumerate(lines) if line.rstrip("\n") == old)
        lines[i] = new + ("\n" if lines[i].endswith("\n") else "")
    fix_id = hashlib.sha256(f"{note.source}{now.isoformat()}".encode()).hexdigest()[:10]
    keep = root / fix_id
    keep.mkdir(parents=True, exist_ok=True)
    (keep / note.path.name).write_text(original)
    note.path.write_text("".join(lines))
    return {"id": fix_id, "path": str(note.path), "kept": str(keep / note.path.name), "at": now,
            "edits": [{"old": o, "new": n} for o, n in edits]}


def fix(settings: Settings, notes: list[Note], flags: list[Flag], ask: Callable[[str, str, dict | None], str],
        now: datetime, write: bool = True) -> list[dict]:
    """Fix what can be fixed in memory files. write False: return the proposed edits only."""
    by_source: dict[str, list[Flag]] = {}
    for f in flags:
        if f.auto:
            by_source.setdefault(f.source, []).append(f)
    done = []
    for note in notes:
        if note.source not in by_source or not fixable(note) or len(done) >= MAX_FIX_FILES:
            continue
        edits = propose_fix(note, by_source[note.source], ask, f"{now:%Y-%m-%d}")
        if not write:
            if edits:
                done.append({"id": "-", "path": str(note.path), "edits": [{"old": o, "new": n} for o, n in edits]})
            continue
        if entry := apply_fix(note, edits, now):
            db.state(settings).update_one({"_id": STATE_KEY}, {"$push": {"fixes": {"$each": [entry], "$slice": -200}}}, upsert=True)
            done.append(entry)
    return done


def undo(settings: Settings, fix_id: str) -> str | None:
    """Put a fixed file back as it was. Returns its path, or None when there is no such fix."""
    state = db.state(settings).find_one({"_id": STATE_KEY}) or {}
    entry = next((f for f in state.get("fixes", []) if f["id"] == fix_id), None)
    if not entry or not Path(entry["kept"]).is_file():
        return None
    Path(entry["path"]).write_text(Path(entry["kept"]).read_text())
    db.state(settings).update_one({"_id": STATE_KEY, "fixes.id": fix_id}, {"$set": {"fixes.$.undone": datetime.now(timezone.utc)}})
    return entry["path"]


def fixes(settings: Settings, limit: int = 20) -> list[dict]:
    return list(reversed((db.state(settings).find_one({"_id": STATE_KEY}) or {}).get("fixes", [])))[:limit]


# ----- the note --------------------------------------------------------------------

def render(flags: list[Flag]) -> str:
    flags = sorted(flags, key=lambda f: (f.title.lower(), f.kind, f.thing.lower()))
    head = ("Written by `recall stale`: memory notes and memories that still name something gone from "
            "this machine or replaced by a newer fact. Fix the note (or say it is history), and its item goes "
            "away on the next check.")
    if not flags:
        return f"{head}\n\nNothing stale found."
    lines = [f"- {f.item()}" for f in flags[:MAX_ITEMS]]
    if len(flags) > MAX_ITEMS:
        lines.append(f"- {len(flags) - MAX_ITEMS} more stale mentions; run `recall stale` to see them all")
    return f"{head}\n\n## Still open\n" + "\n".join(lines)


def publish(settings: Settings, text: str, now: datetime, store=ingest.store) -> bool:
    """Write the note when it changed. Returns whether it was written."""
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    seen = db.state(settings).find_one({"_id": STATE_KEY}) or {}
    if seen.get("digest") == digest:
        return False
    store(settings, STALE_SOURCE, STALE_TITLE, text, STALE_TAGS, {"created_at": now})
    db.state(settings).update_one({"_id": STATE_KEY}, {"$set": {"digest": digest}}, upsert=True)
    return True


# ----- running ----------------------------------------------------------------------

@dataclass
class Result:
    flags: list[Flag]
    new_names: list[dict]
    written: bool
    fixed: list[dict]


def run(settings: Settings, ask: Callable[[str, str, dict | None], str] | None, now: datetime | None = None,
        since: datetime | None = None, write: bool = True, units: set[str] | None | bool = True,
        do_fix: bool = True) -> Result:
    """One check. ask None: no model, so no new old names (the ones already kept are still looked for)."""
    now = now or datetime.now(timezone.utc)
    state = db.state(settings).find_one({"_id": STATE_KEY}) or {}
    names: list[dict] = [n for n in state.get("names", []) if n["at"].replace(tzinfo=timezone.utc) > now - timedelta(days=SWEEP_DAYS)]
    start = since or (state.get("read_until") or now - timedelta(days=FIRST_DAYS)).replace(tzinfo=timezone.utc)
    new_names: list[dict] = []
    if ask:
        have = {n["old"].lower() for n in names}
        for r in retirements(settings, start):
            at = r["retired"]["at"].replace(tzinfo=timezone.utc)
            for old, new in name_pairs(r["text"], r["newer"], ask):
                if old.lower() not in have:
                    have.add(old.lower())
                    new_names.append({"old": old, "new": new, "at": at, "by": r["retired"].get("by"),
                                      "because": r["newer"][:300]})
    names += new_names
    from . import current

    try:
        stack_names = _stack_names(settings)
        protected = {n["old"].lower() for n in stack_names}
        sweep = stack_names + [n for n in names if n["old"].lower() not in protected]
    except current.Invalid:
        sweep = names      # `recall doctor` reports the broken file
    notes = load_notes(settings)
    found_units = system_units() if units is True else (units or None)
    dismissed = set((db.state(settings).find_one({"_id": "stack-dismissed"}) or {}).get("ids", []))

    def scan(notes):
        texts = {n.source: n.text for n in notes}
        return gone_flags(notes, units=found_units) + [
            f for f in name_flags(notes, sweep) if conflict_id(f, texts[f.source]) not in dismissed]

    flags = scan(notes)
    fixed: list[dict] = []
    if ask and do_fix:
        fixed = fix(settings, notes, flags, ask, now, write)
        if write and fixed:     # look again at what was changed, so its items go now, not after the next sync
            changed = {e["path"] for e in fixed}
            notes = [Note(n.source, n.title, n.path.read_text(), n.tags) if n.path and str(n.path) in changed else n for n in notes]
            flags = scan(notes)
    written = False
    if write:
        fields = {"names": names, "last_run": now, "count": len(flags)}
        if ask:
            fields["read_until"] = now
        db.state(settings).update_one({"_id": STATE_KEY}, {"$set": fields}, upsert=True)
        written = publish(settings, render(flags), now)
    return Result(flags, new_names, written, fixed)


def due(settings: Settings, now: datetime) -> bool:
    last = (db.state(settings).find_one({"_id": STATE_KEY}) or {}).get("last_run")
    return not last or last.replace(tzinfo=timezone.utc) <= now - EVERY
