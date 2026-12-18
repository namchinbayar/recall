"""The stack: what this machine uses now, one value per job, with what each value replaced.

Notes go stale because the same fact ("secrets are in 1Password") is written in many places and
only some are updated when it changes. The stack is the one place that says what is used now. It
lives in recall's database, so the recall app, the iPhone app, the assistants (the set_stack tool)
and `recall stack set` all change the same thing. Each job has:

- a value: "password manager" = "1Password";
- its history: every earlier value with when it was used, so `recall stale` can find notes that
  still name an old one;
- a check and expect (optional): a shell command run on this machine by `recall doctor`, whose output
  must contain expect. Its last result is kept here, so the apps can show whether the machine agrees.

`recall doctor` also writes the stack to CURRENT_FILE (~/.config/recall/current.toml) as a plain
copy for scripts. The copy is never read back while the database answers.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from pymongo.errors import DuplicateKeyError

from . import current, db
from .config import Settings

FRESH_FOR = timedelta(minutes=30)


class Conflict(ValueError):
    """An edit or review based on an obsolete version."""

    def __init__(self):
        super().__init__("This item changed. Reload the page and review the latest version.")


MAX_JOB = 60
MAX_VALUE = 120
MAX_CHECK = 500
MAX_GROUP = 40
MAX_OUTPUT = 300
ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def slug(job: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", job.lower()).strip("-")


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value else None


@dataclass
class Change:
    value: str
    since: datetime | None = None
    until: datetime | None = None
    by: str = ""

    def public(self) -> dict:
        return {"value": self.value, "since": _iso(self.since), "until": _iso(self.until), "by": self.by}


@dataclass
class Item:
    id: str
    job: str
    value: str
    group: str = ""
    check: str = ""
    expect: str = ""
    since: datetime | None = None
    by: str = ""
    history: list[Change] = field(default_factory=list)   # newest first
    result: dict | None = None                             # {ok, output, at} from the last check
    revision: str = "0"

    def status(self, now: datetime | None = None) -> str:
        if not self.check:
            return "none"
        if not self.result:
            return "waiting"
        if self.result.get("pending"):
            return "approval"
        at = _utc(self.result.get("at"))
        age = (now or datetime.now(timezone.utc)) - at if at else None
        if age is None or age > FRESH_FOR or age < -timedelta(minutes=1):
            return "stale"
        return "ok" if self.result.get("ok") else "bad"

    @property
    def was(self) -> tuple[str, ...]:
        seen, out = {self.value.lower()}, []
        for change in self.history:
            if change.value.lower() not in seen:
                seen.add(change.value.lower())
                out.append(change.value)
        return tuple(out)

    def slot(self) -> current.Slot:
        return current.Slot(self.job, self.value, self.was, self.check, self.expect)

    def public(self) -> dict:
        result = None
        if self.result:
            result = {"ok": bool(self.result.get("ok")), "output": self.result.get("output", ""),
                      "at": _iso(self.result.get("at"))}
        return {"id": self.id, "revision": self.revision, "status": self.status(),
                "job": self.job, "value": self.value, "group": self.group,
                "check": self.check, "expect": self.expect, "since": _iso(self.since), "by": self.by,
                "was": list(self.was), "history": [c.public() for c in self.history], "result": result}


def _item(doc: dict) -> Item:
    return Item(doc["_id"], doc["job"], doc["value"], doc.get("group", ""), doc.get("check", ""),
                doc.get("expect", ""), _utc(doc.get("since")), doc.get("by", ""),
                [Change(h["value"], _utc(h.get("since")), _utc(h.get("until")), h.get("by", ""))
                 for h in doc.get("history", [])],
                {**doc["result"], "at": _utc(doc["result"].get("at"))} if doc.get("result") else None,
                doc.get("revision", "0"))


def initialized(settings: Settings) -> bool:
    """Removed jobs still prove that the legacy file has already been migrated."""
    return db.stack(settings).find_one({}) is not None


def _version(doc: dict) -> dict:
    return {"_id": doc["_id"], "revision": doc.get("revision", {"$exists": False})}


def items(settings: Settings) -> list[Item]:
    """Every job in the stack, in the order they were added."""
    return [_item(d) for d in db.stack(settings).find({"removed": {"$exists": False}}).sort([("order", 1), ("_id", 1)])]


def get(settings: Settings, ident: str) -> Item | None:
    doc = db.stack(settings).find_one({"_id": ident, "removed": {"$exists": False}})
    return _item(doc) if doc else None


def _clean(text: str | None, name: str, limit: int) -> str | None:
    if text is None:
        return None
    text = " ".join(str(text).split()) if name != "check" else str(text).strip()
    if len(text) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    return text


def set_value(settings: Settings, job: str, value: str, by: str, *, check: str | None = None,
              expect: str | None = None, group: str | None = None, was: tuple[str, ...] = (),
              now: datetime | None = None, revision: str | None = None) -> Item:
    """Make value the one used for job, adding the job when it is new. The value it replaces goes
    into the history. check, expect and group change only when given ("" clears them). When the
    check expected the old value, it now expects the new one, so a check written for "Ghostty"
    keeps working after the change. Raises ValueError for an empty or too long field."""
    now = now or datetime.now(timezone.utc)
    job = _clean(job, "job", MAX_JOB) or ""
    value = _clean(value, "value", MAX_VALUE) or ""
    if not job or not slug(job):
        raise ValueError("the job needs a name, e.g. terminal")
    if not value:
        raise ValueError("the value is missing")
    check, expect, group = _clean(check, "check", MAX_CHECK), _clean(expect, "expect", MAX_VALUE), _clean(group, "group", MAX_GROUP)
    from .sync import refuse_secret

    for field in (job, value, check, expect, group, *was):
        if field:
            refuse_secret(field)
    ident = slug(job)
    col = db.stack(settings)
    doc = col.find_one({"_id": ident})
    actual = "new" if not doc or doc.get("removed") else doc.get("revision", "0")
    if revision is not None and revision != actual:
        raise Conflict()
    next_version = uuid.uuid4().hex
    if doc is None or doc.get("removed"):
        if bool(check) != bool(expect):
            raise ValueError("a check needs the text its output must contain (expect), and the other way round")
        order = (col.find_one({}, sort=[("order", -1)]) or {}).get("order", 0) + 1
        fresh = {"_id": ident, "revision": next_version, "job": job, "value": value, "group": group or "", "check": check or "",
                 "expect": expect or "", "since": now, "by": by, "order": order,
                 "history": [{"value": w, "by": "imported"} for w in was if w.lower() != value.lower()]}
        if doc is not None:     # added again after removing it: keep what it was before
            fresh["history"] = [{"value": doc["value"], "since": doc.get("since"), "until": doc["removed"]["at"], "by": doc.get("by", "")}] + doc.get("history", [])
        try:
            if doc is None:
                col.insert_one(fresh)
            elif not col.replace_one(_version(doc), fresh).modified_count:
                raise Conflict()
        except DuplicateKeyError as exc:
            raise Conflict() from exc
        return _item(fresh)

    old = _item(doc)
    new_check = old.check if check is None else check
    new_expect = old.expect if expect is None else expect
    changes: dict = {"job": job, "revision": next_version}
    if group is not None:
        changes["group"] = group
    update: dict = {}
    if value != old.value:
        changes.update({"value": value, "since": now, "by": by})
        if value.lower() != old.value.lower():   # a new spelling of the same thing is not a change of tool
            update["$push"] = {"history": {"$each": [{"value": old.value, "since": old.since, "until": now, "by": old.by}],
                                           "$position": 0}}
            if expect is None and old.expect and old.expect.lower() == old.value.lower():
                new_expect = value
    if bool(new_check) != bool(new_expect):
        raise ValueError("a check needs the text its output must contain (expect), and the other way round")
    changes.update({"check": new_check, "expect": new_expect})
    if (new_check, new_expect, value.lower()) != (old.check, old.expect, old.value.lower()):
        update["$unset"] = {"result": ""}   # the last result was for something else
    update["$set"] = changes
    if not col.update_one(_version(doc), update).modified_count:
        raise Conflict()
    saved = get(settings, ident)
    if not saved or saved.revision != next_version:
        raise Conflict()
    return saved


def remove(settings: Settings, ident: str, by: str, now: datetime | None = None, *, revision: str | None = None) -> bool:
    """Take a job off the stack. It is kept (removed), so its names still count as old ones."""
    now = now or datetime.now(timezone.utc)
    query = {"_id": ident, "removed": {"$exists": False}}
    if revision is not None:
        query["revision"] = {"$exists": False} if revision == "0" else revision
    update = {"removed": {"at": now, "by": by}, "revision": uuid.uuid4().hex}
    return db.stack(settings).update_one(query, {"$set": update}).modified_count == 1


def old_names(settings: Settings) -> list[dict]:
    """Entries for the stale sweep: every earlier value, of current jobs and removed ones alike.
    A removed job's last value counts too: nothing uses it now."""
    out = []
    for doc in db.stack(settings).find({}):
        it = _item(doc)
        names = list(it.was) + ([it.value] if doc.get("removed") else [])
        out += [{"old": w, "new": "" if doc.get("removed") else it.value, "by": "current", "auto": False} for w in names]
    return out


def record(settings: Settings, results: list[current.Result], now: datetime | None = None) -> None:
    """Keep each check's result with its job, for the apps."""
    now = now or datetime.now(timezone.utc)
    col = db.stack(settings)
    for r in results:
        query = {"_id": slug(r.slot.job), "value": r.slot.value, "removed": {"$exists": False},
                 "check": r.slot.check, "expect": r.slot.expect}
        result = {"ok": r.ok, "output": r.output[-MAX_OUTPUT:], "at": now}
        if r.pending:
            result["pending"] = True
        col.update_one(query, {"$set": {"result": result}})


def import_slots(settings: Settings, slots: list[current.Slot], now: datetime | None = None) -> int:
    """Add the jobs of the old current-setup file that the stack does not have yet."""
    have = {d["_id"] for d in db.stack(settings).find({}, {"_id": 1})}
    added = 0
    for s in slots:
        if slug(s.job) not in have:
            set_value(settings, s.job, s.value, "imported", check=s.check, expect=s.expect, was=s.was, now=now, revision="new")
            added += 1
    return added


def _toml(text: str) -> str:
    # JSON basic string escapes also work in TOML. Keep non-BMP characters intact.
    return json.dumps(text, ensure_ascii=False).replace(chr(127), r"\u007f")


def export(found: list[Item]) -> str:
    """The stack as the TOML copy in CURRENT_FILE (same shape the file always had)."""
    lines = ["# What this machine uses now: a copy of the stack in recall, written by `recall doctor`.",
             "# Change it in the recall app (stack), with `recall stack set`, or through an assistant;",
             "# edits made here are overwritten.", ""]
    for it in found:
        lines.append("[[slot]]")
        lines.append(f"job = {_toml(it.job)}")
        lines.append(f"value = {_toml(it.value)}")
        if it.was:
            lines.append("was = [" + ", ".join(_toml(w) for w in it.was) + "]")
        if it.check:
            lines.append(f"check = {_toml(it.check)}")
            lines.append(f"expect = {_toml(it.expect)}")
        lines.append("")
    return "\n".join(lines)
