"""One read-only view of work for the catch-up tool and the inline dashboard."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePath

from . import openitems, when
from .agent import memory

PROJECT = re.compile(r"[a-z0-9][a-z0-9._-]{0,47}")
DEFAULT_LIMIT = 6
ACTIONS = {"step": "decide or act", "todo": "continue", "waiting": "follow up",
           "check": "verify", "idea": "explore", "other": "review"}


def project_name(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip().lower()
    if not PROJECT.fullmatch(value):
        raise ValueError("use a project name like recall or luna-shell")
    return value


def folder_project(folder: str) -> str:
    parts = PurePath(folder.lower()).parts
    for i in range(len(parts) - 1):                 # a worktree belongs to the checkout it was cut from
        if parts[i:i + 2] == (".claude", "worktrees"):
            parts = parts[:i]
            break
    for root in ("projects", "repos", "src"):
        if root in parts and parts.index(root) + 1 < len(parts):
            return parts[parts.index(root) + 1]
    return parts[-1] if parts and PROJECT.fullmatch(parts[-1]) else ""


def clip(text: str, size: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def sessions(settings, days, project=None, *, now=None, load=None, store=None):
    from . import serve

    now = now or datetime.now(timezone.utc)
    rows = (load or serve._note_chunks)(settings, now - timedelta(days=days))
    rows = [r for r in rows if not {"room", "vault"}.intersection(r.get("tags") or [])]
    notes = openitems.read_notes(rows)
    if project:
        notes = [n for n in notes if folder_project(n.folder or "") == project or
                 (not n.folder and re.search(rf"(?<![\w.-]){re.escape(project)}(?![\w-])", n.title, re.I))]
    opened = serve.open_items(settings, {"days": days, "limit": 1000}, now, store=store, sessions=notes)
    by_source = {n["source"]: n for n in opened["notes"]}
    out = []
    for note in notes:
        n = by_source.get(note.source, {})
        title = serve._TITLE_DAY.sub("", note.title.removeprefix("Session: ")).strip() or note.source
        decision = openitems.sections(note.text, ["decisions"]).splitlines()[1:]
        out.append({
            "id": note.source, "title": title,
            "date": note.when.astimezone(when.zone()).date().isoformat() if note.when else "?",
            "where": "Hermes" if note.kind == "hermes" else note.folder or ("Codex" if note.kind == "codex" else "Claude Code"),
            "project": folder_project(note.folder or "") or project or "",
            "decision": clip(" ".join(decision).lstrip("- "), 320),
            "items": [{"id": key, "kind": k, "text": t, "action": ACTIONS.get(k, "review")}
                      for key, k, t in zip(n.get("ids", []), n.get("kinds", []), n.get("items", []))],
        })
    return out


def select(notes, limit):
    """Prefer actionable sessions, round-robin across projects, then show newest first."""
    if limit is None or len(notes) <= limit:
        return notes
    seen, ranked = {}, []
    for i, note in enumerate(notes):
        key = note["project"] or note["where"]
        priority = min((openitems.KIND_ORDER.index(item["kind"]) for item in note["items"]
                        if item["kind"] in openitems.KIND_ORDER), default=4)
        ranked.append((priority, i, key))
    picks = []
    for priority, i, key in sorted(ranked):
        picks.append((priority + 2 * seen.get(key, 0), i))
        seen[key] = seen.get(key, 0) + 1
    # Keep the newest even when it is complete.
    ranked_others = [i for _, i in sorted(picks) if i]
    chosen = {0, *ranked_others[:limit - 1]}
    return [n for i, n in enumerate(notes) if i in chosen]


def render(notes, days, limit=DEFAULT_LIMIT):
    selected = select(notes, limit)
    lines = [f"# Sessions in the last {days} day{'s' if days != 1 else ''}, newest first"]
    if not selected:
        return lines[0] + "\nnone"
    if len(selected) < len(notes):
        lines.append(f"Showing {len(selected)} of {len(notes)}. Use project or full=true for more.")
    for n in selected:
        title = clip(n["title"], 100) if limit else n["title"]
        where = clip(n["where"], 80) if limit else n["where"]
        lines.append(f"- {n['date']}  {title}  ({where}; {n['id']})")
        if n["decision"]:
            lines.append("    decision: " + clip(n["decision"], 140 if limit else 320))
        for item in n["items"][:2 if limit else None]:
            label = "" if item["kind"] == openitems.OTHER else f" ({item['action']})"
            body = clip(item["text"], 170) if limit else item["text"]
            lines.append(f"    open{label}: {body}  [{item['id']}]")
        if limit and len(n["items"]) > 2:
            lines.append(f"    +{len(n['items']) - 2} more in open_items")
    return "\n".join(lines) + "\nSearch by session id for the note. Close resolved items with close_open_item."


def dashboard(settings, days, project):
    notes = sessions(settings, days, project)
    rows = memory.recent(settings, 100, tag=f"project:{project}" if project else None)
    cards = memory.review(rows)
    timeline, actions = [], []
    for n in notes:
        timeline.append({**n, "title": clip(n["title"], 140), "where": clip(n["where"], 80),
                         "items": len(n["items"])})
        for item in n["items"]:
            actions.append({**item, "text": clip(item["text"], 420), "session": n["id"],
                            "title": timeline[-1]["title"], "date": n["date"]})
    priorities = {kind: i for i, kind in enumerate(openitems.KIND_ORDER)}
    actions.sort(key=lambda a: priorities.get(a["kind"], len(priorities)))
    return {"days": days, "project": project, "sessions": timeline[:60], "actions": actions[:60],
            "memories": cards[:30], "counts": [len(actions), len(timeline), len(cards)]}
