"""The profile in sections, put together for whoever asks.

`recall learn` writes one profile under five headings. An assistant rarely needs all five: a
coding session in one project needs that project's line, not every project's, and a client
with little room needs who the user is and how to work with them and nothing else. This module
splits the stored text at its headings and returns the parts a request names.

Nothing here calls a model or changes what is stored: a profile written before sections existed
is read the same way, and one whose headings cannot be found is returned whole."""

from __future__ import annotations

import re

# section -> (the heading shown, how a heading for it starts in the stored text)
SECTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "identity": ("Who they are", ("who ",)),
    "preferences": ("How to work with them", ("how to work", "working with", "preferences")),
    "stack": ("Machines and tools", ("machines", "tools", "stack")),
    "projects": ("Projects", ("project",)),
    "focus": ("Lately", ("lately", "recent", "current focus")),
}
NAMES = tuple(SECTIONS)
COMPACT = ("identity", "preferences")
COMPACT_CHARS = 700

_BOLD = re.compile(r"^\s*(?:#{1,4}\s+|[-*]\s+)?\*\*(.+?)\*\*\s*:?\s*(.*)$")
_HASH = re.compile(r"^\s*#{1,4}\s+(.+?)\s*:?\s*()$")


def _section(title: str) -> str | None:
    low = title.strip().rstrip(":").strip().casefold()
    if len(low) > 40:
        return None
    return next((name for name, (_, starts) in SECTIONS.items() if low.startswith(starts)), None)


def split(text: str) -> dict[str, str]:
    """The profile's sections by name, in the order written. Empty when no heading is recognized."""
    out: dict[str, list[str]] = {}
    current: str | None = None
    lead: list[str] = []
    for line in (text or "").splitlines():
        m = _BOLD.match(line) or _HASH.match(line)
        name = _section(m.group(1)) if m else None
        if name:
            current = name
            out.setdefault(name, [])
            if m.group(2).strip():
                out[name].append(m.group(2).strip())
        elif current is None:
            lead.append(line)
        else:
            out[current].append(line)
    if not out:
        return {}
    if any(line.strip() for line in lead):          # words before the first heading say who this is
        out["identity"] = [*lead, *out.get("identity", [])]
    return {name: "\n".join(lines).strip() for name, lines in out.items() if "\n".join(lines).strip()}


def _about(body: str, project: str) -> str:
    """The lines of a section that name the project (a bullet with the lines under it); the whole
    section when none does."""
    want = project.casefold()
    kept, taking = [], False
    for line in body.splitlines():
        starts = bool(re.match(r"^\s{0,1}[-*•]\s+|^\S", line))
        if starts:
            taking = want in line.casefold()
        if taking:
            kept.append(line)
    return "\n".join(kept).strip() or body


def assemble(text: str, sections: list[str] | tuple[str, ...] | None = None, project: str | None = None,
             compact: bool = False) -> str:
    """The profile for one request.

    `sections` names the parts wanted, in the stored order (unknown names are refused). `project`
    narrows Projects, and Lately when it mentions the project, to that project. `compact` is who
    the user is and how to work with them, with the project's line when one is named, cut to
    COMPACT_CHARS. A profile without recognizable headings comes back whole (cut when compact)."""
    if bad := [s for s in sections or () if s not in SECTIONS]:
        raise ValueError(f"unknown profile section {bad[0]!r}; choose from: {', '.join(NAMES)}")
    text = (text or "").strip()
    parts = split(text)
    if not parts:
        if compact and len(text) > COMPACT_CHARS:
            return text[:COMPACT_CHARS].rstrip() + "…"
        return text
    if sections:
        wanted = list(sections)
    elif compact:
        wanted = [*COMPACT, *(["projects"] if project else [])]
    else:
        wanted = list(NAMES)
    project = (project or "").strip()
    out = []
    for name in NAMES:
        if name not in wanted or name not in parts:
            continue
        body = parts[name]
        if project and name in ("projects", "focus"):
            narrowed = _about(body, project)
            if compact and narrowed == body:
                continue                             # nothing names the project: a compact profile leaves the list out
            body = narrowed
        out.append(f"**{SECTIONS[name][0]}**\n{body}")
    whole = "\n\n".join(out)
    if compact and len(whole) > COMPACT_CHARS:
        whole = whole[:COMPACT_CHARS].rsplit("\n", 1)[0].rstrip() + "\n…"
    return whole
