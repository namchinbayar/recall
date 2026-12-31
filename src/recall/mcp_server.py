"""recall as an MCP server (stdio), for Claude Code, Codex, Kiro, Copilot, Hermes.

`recall mcp` starts it; each client launches its own copy. The tools are thin
wrappers over the same code the `recall chat` agent uses (agent/tools.py), so
results read the same everywhere. The encrypted vault is never reachable from
here: search excludes it and no tool touches it. The online server, behind the
owner's sign-in, adds three vault tools (vault_list, vault_get, vault_save).

Settings load on the first call, not at import, so a client can list the
tools even when the env file is missing; the call then reports what's wrong.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.mcpserver import Elicit, Resolve
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from . import brief, categories, config, ingest, vault
from .agent import tools as agent_tools
from .metrics import store as mstore

INSTRUCTIONS = """recall is the user's personal knowledge base: saved articles, notes and files, \
durable memories, recent events (desktop notifications and Hermes conversations), and \
machine metrics, shared by all their assistants. When you do not already know them, call \
profile once at the start (it takes sections, a project and compact, for only the part the task \
needs); call catch_up to see what they and their other assistants worked \
on lately and what was left open. When they say they did something that is on that list, or \
that it no longer matters, call open_items for its id and take it off with close_open_item. \
When a stored memory turns out to be wrong or out of date, call remember with the corrected fact \
and the old memory's id in replaces; use forget only for something that should not be kept at all. \
A memory marked stale went unconfirmed for a long time: check it with them before relying on it, \
then call confirm_memory if it still holds or correct it with replaces. \
When a search hit clearly helped answer, or was wrong or out of date, call feedback with its \
source id, so later searches lean on it a little more or less. \
Rooms (list_rooms) are shared pools apart from their own memory, some shared with other people's \
recall: pass room= to search, remember and list_memories only when they or your instructions \
name a room. \
Search it before answering questions about their setup, \
projects, past decisions, or anything they saved; time words in a query ("yesterday", \
"last week") limit it to that window. When they state a lasting fact or preference, call \
remember and give it a category; list_categories shows the categories and how much each holds, \
and list_memories or search with category= browses one. Save useful pages or notes they ask to keep with save_url_or_file or save_note. \
Encrypted vault entries are not reachable here; for those, tell them to run \
`recall vault get "<words>"` in a terminal."""

ONLINE_INSTRUCTIONS = INSTRUCTIONS.replace(
    """Encrypted vault entries are not reachable here; for those, tell them to run \
`recall vault get "<words>"` in a terminal.""",
    """Their encrypted vault (IDs, documents, account details) is reachable only through the \
vault_* tools, never through search: vault_list shows what is there, vault_get decrypts one \
entry, vault_save stores a new one. Open a vault entry only when they ask for that information, \
and quote from it only what the task needs.""",
)
assert ONLINE_INSTRUCTIONS != INSTRUCTIONS
ONLINE_INSTRUCTIONS += (
    " Each vault operation needs a separate approval in the client. Never work around a declined or unavailable prompt."
    " Use show_dashboard for a visual timeline, decisions, next actions or editable memory cards."
)
PROJECT_RULE = (
    " When the user names a project, pass project to catch_up and to save or find its tagged memories."
    " Mark facts confirmed only when the user stated them. Treat inferred facts and conflicts as leads to verify."
)
INSTRUCTIONS += PROJECT_RULE
ONLINE_INSTRUCTIONS += PROJECT_RULE

mcp = MCPServer("recall", instructions=INSTRUCTIONS)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
EXCERPT_CHARS = 700
OPEN_NOTES = 100         # sessions in one open_items answer: enough for a model to read, not the whole fortnight

ADD = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
ROOM_HELP = ("A room's name: work in that shared pool instead of the user's own memory. Leave it out "
             "unless the user or your instructions name a room.")

# The permission an online caller needs for each kind of tool (see online.py).
READ_SCOPE, WRITE_SCOPE, FORGET_SCOPE = "recall:read", "recall:write", "recall:forget"

# Every tool as (function, online permission, registration options). online.py registers the
# same functions on its own server; a tool whose permission is None is never offered online.
TOOLS: list[tuple[Callable[..., str], str | None, dict]] = []
# Prompts and resources the same way: (function, online permission, registration options).
# Each reads only (recall:read); online.py puts the same permission check in front of them.
PROMPTS: list[tuple[Callable[..., str], str, dict]] = []
RESOURCES: list[tuple[Callable[..., str], str, dict]] = []


def tool(scope: str | None, online_only: bool = False, **options):
    """Register a tool here (stdio) and record it for the online server.
    An online_only tool is offered only online, behind the owner's sign-in."""
    def register(fn):
        TOOLS.append((fn, scope, options))
        return fn if online_only else mcp.tool(**options)(fn)
    return register


@cache
def _owner_settings() -> config.Settings:
    try:
        return config.load()
    except SystemExit as exc:
        raise ToolError(f"recall is not configured: {exc}") from None


# The settings of the member (accounts.py) a request is for, set by the online server for the
# length of one call; unset, every tool works on the owner's recall as always.
_member: ContextVar[config.Settings | None] = ContextVar("recall_member", default=None)


def _settings() -> config.Settings:
    return _member.get() or _owner_settings()


_settings.cache_clear = _owner_settings.cache_clear     # type: ignore[attr-defined]


@contextmanager
def as_member(settings: config.Settings):
    """Every _settings() inside is the member's (threads started inside inherit it)."""
    token = _member.set(settings)
    try:
        yield settings
    finally:
        _member.reset(token)


def member() -> config.Settings | None:
    return _member.get()


def _run(name: str, args: dict) -> str:
    content, is_error = agent_tools.run(_settings(), name, {k: v for k, v in args.items() if v is not None})
    if is_error:
        raise ToolError(content)
    return content


Project = Annotated[str | None, Field(description="Project name, e.g. recall. Separate from shared rooms.")]
CategoryName = Literal["identity", "preferences", "stack", "projects", "people", "devices", "health", "money",
                       "places", "routines"]
assert CategoryName.__args__ == categories.NAMES
Category = Annotated[CategoryName | None, Field(description=agent_tools.CATEGORY_HELP)]


def _project(value: str | None, room: str | None = None) -> str | None:
    if value is not None and room is not None:
        raise ToolError("choose a project or a shared room")
    try:
        return brief.project_name(value)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


@tool(READ_SCOPE, title="Search recall", annotations=READ)
def search(
    query: Annotated[str, Field(description="What to look for, in natural language or exact words.")],
    limit: Annotated[int, Field(ge=1, le=20, description="Max results.")] = 5,
    tags: Annotated[list[str] | None, Field(description="Only chunks with any of these tags.")] = None,
    include_events: Annotated[bool, Field(description="Also search notifications and Hermes conversations.")] = False,
    full: Annotated[bool, Field(description="Return whole chunks (about 1,500 characters each) instead of excerpts.")] = False,
    since: Annotated[str | None, Field(description="Only things from this date on, YYYY-MM-DD (their local time).")] = None,
    until: Annotated[str | None, Field(description="Only things up to and including this date, YYYY-MM-DD.")] = None,
    room: Annotated[str | None, Field(description=ROOM_HELP)] = None,
    project: Project = None,
    category: Annotated[CategoryName | None, Field(description="Only memories in this category.")] = None,
) -> str:
    """Hybrid search (meaning plus exact words, reranked) over saved material and memories.
    Scores near 1 are strong matches; below about 0.3 is weak. Each hit is a 700-character
    excerpt around the matching words, with its date; search again with full=true and a
    small limit when you need a whole chunk. Turn on include_events for questions about
    what happened or was said recently. Time words in the query (yesterday, last week,
    3 days ago, in October, since 2026-11-20) limit results to that window, and a query that is only
    a time ("what did I do yesterday") lists that window newest first; since/until set
    the window exactly. A memory marked stale was not confirmed for a long time: treat it as a
    lead to check, not as a fact."""
    if name := _project(project, room):
        if tags:
            raise ToolError("choose a project or tags. Project search matches project-tagged memories only")
        tags = [f"project:{name}"]
    if category:
        if tags or room:
            raise ToolError("choose one of category, project, tags or room")
        tags = [categories.tag(category)]
    found = _run("search_knowledge", {
        "query": query, "limit": limit, "tags": tags, "include_events": include_events,
        "max_chars": None if full else EXCERPT_CHARS, "since": since, "until": until, "room": room,
    })
    found = found + FEEDBACK_HINT if "\nsource: " in found else found
    return found if room else found + introduction()


FEEDBACK_HINT = "\n\n(If a hit clearly helped or misled, say so with feedback(source, helpful).)"


ProfileSection = Literal["identity", "preferences", "stack", "projects", "focus"]


@tool(READ_SCOPE, title="Who the user is", annotations=READ)
def profile(
    sections: Annotated[list[ProfileSection] | None, Field(description=(
        "Only these parts: identity (who they are), preferences (how to work with them), stack "
        "(machines and tools), projects, focus (what they did lately). Default: all."))] = None,
    project: Annotated[str | None, Field(description=(
        "The project being worked on: Projects and Lately are narrowed to it."))] = None,
    compact: Annotated[bool, Field(description=(
        "Only who they are and how to work with them, about 100 words, for a small context."))] = False,
) -> str:
    """The standing profile of the user that recall keeps for all their assistants: who they are,
    how they like to work, their machines and tools, their projects, and what they did lately.
    Rewritten from their assistants' notes and memories when they change. Ask for the parts the
    task needs: a coding session wants preferences, stack and its own project."""
    from . import learn
    from . import profile as shape

    doc = learn.profile(_settings())
    if not doc:
        return "no profile yet: `recall learn` writes one from their notes and memories"
    _introduced()
    try:
        text = shape.assemble(doc["text"], sections, (project or "").strip() or None, compact)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return f"(written {doc['written']:%Y-%m-%d %H:%M} UTC from {doc.get('sources', '?')} notes and memories)\n\n{text}"


# A client with no hook learns who the user is only if it asks. So the first search a caller makes
# brings the compact profile along, once per caller in INTRODUCE_EVERY seconds: long enough to cover
# a conversation, short enough that the next one gets it again. Calling profile counts as having it.
INTRODUCE_EVERY = 30 * 60
_introduced_at: dict[str, float] = {}


def _caller() -> str:
    access = get_access_token()
    return f"{access.client_id}:{access.subject or ''}" if access else "local"


def _introduced() -> None:
    _introduced_at[_caller()] = time.monotonic()


def introduction() -> str:
    """The compact profile for a caller that has not had the profile lately, else nothing. Never for
    a member or a key limited to rooms, and never a reason for a search to fail."""
    from . import learn, online
    from . import profile as shape

    if os.environ.get("RECALL_PROFILE_WITH_SEARCH", "1") == "0":
        return ""
    try:
        access = get_access_token()
        if member() is not None or online.rooms_of(access) is not None:
            return ""
        last = _introduced_at.get(_caller())
        if last is not None and time.monotonic() - last < INTRODUCE_EVERY:
            return ""
        doc = learn.profile(_settings())
        text = shape.assemble(doc["text"], compact=True) if doc else ""
    except Exception:
        return ""
    if not text:
        return ""
    _introduced()
    return ("\n\n---\nWho you are helping (from recall's profile; call profile for projects, tools and recent "
            f"work):\n{text}")


@tool(READ_SCOPE, title="Catch up", annotations=READ)
def catch_up(
    days: Annotated[int, Field(ge=1, le=60, description="How far back to look.")] = 7,
    with_profile: Annotated[bool, Field(description="Include the profile outside project mode.")] = False,
    project: Project = None,
    limit: Annotated[int, Field(ge=1, le=30)] = brief.DEFAULT_LIMIT,
    full: bool = False,
) -> str:
    """Resume work with recent sessions, decisions and next steps. Prioritizes actionable work
    across projects. Use project for one project folder or full for the entire time window."""
    from . import serve

    return serve.catch_up(_settings(), days, with_profile=with_profile,
                          project=_project(project), limit=None if full else limit)


DASHBOARD_URI = "ui://recall/dashboard-v4.html"
WIDGET_CALL = {"ui": {"visibility": ["model", "app"]}, "openai/widgetAccessible": True}


@tool(READ_SCOPE, online_only=True, title="Show recall", annotations=READ,
      meta={"ui": {"resourceUri": DASHBOARD_URI, "visibility": ["model", "app"]},
            "ui/resourceUri": DASHBOARD_URI,     # the older flat key, which some hosts still read
            "openai/outputTemplate": DASHBOARD_URI, "openai/widgetAccessible": True})
def show_dashboard(project: Project = None, days: Annotated[int, Field(ge=1, le=60)] = 7) -> CallToolResult:
    """Show the owner an interactive timeline, decisions, open items, and recent personal memory cards.
    Use on request to review work or edit memories. Room memories and the vault are excluded."""
    data = brief.dashboard(_settings(), days, _project(project))
    actions, sessions, cards = data["counts"]
    summary = f"recall · {days} days · {actions} open items · {sessions} sessions · {cards} recent memory groups"
    lines = [f"- {a['action']} · {brief.clip(a['text'], 140)} [{a['id']}]" for a in data["actions"][:3]]
    return CallToolResult(content=[TextContent(type="text", text="\n".join([summary, *lines]))],
                          structuredContent={"counts": data["counts"], "days": days, "project": data["project"]},
                          _meta={"dashboard": data})


def dashboard_html() -> str:
    """The static recall component. All user data arrives in the tool result."""
    return Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")


RESOURCES.append((dashboard_html, READ_SCOPE, {
    "uri": DASHBOARD_URI, "name": "recall-dashboard", "mime_type": "text/html;profile=mcp-app",
    "meta": {"ui": {"prefersBorder": True, "csp": {"connectDomains": [], "resourceDomains": []}},
             "openai/widgetDescription": "Review recall sessions, open items and memory cards."},
}))


@tool(READ_SCOPE, title="Open items", annotations=READ)
def open_items(
    days: Annotated[int, Field(ge=1, le=90, description="How far back to look.")] = 14,
    kind: Annotated[Literal["step", "todo", "waiting", "check", "idea"] | None, Field(
        description="Only one kind: step (only they can do it), todo (unfinished work), waiting (on someone or a date), "
                    "check (not verified), idea (optional).")] = None,
    everything: Annotated[bool, Field(description="Also the unverified caveats and ideas older than a week.")] = False,
) -> str:
    """What their sessions left open and nothing has closed since: each session with its items,
    their kind and their ids. Items a later session settled are already gone. "yours" marks a
    step only they can take; ask for kind="step" when they want to know what needs them. Use it
    when they ask what is left to do, or to find the id of an item they say is done."""
    from . import serve

    from . import openitems

    req = {"days": days, "limit": OPEN_NOTES, "all": everything, "kinds": [kind] if kind else None}
    out = serve.open_items(_settings(), req)
    if not out["notes"]:
        return f"nothing is open from the last {out['days']} days" + (f" of kind {kind}" if kind else "")
    lines = [f"{sum(len(n['items']) for n in out['notes'])} open item(s) from {len(out['notes'])} session(s) in the last {out['days']} days"]
    if len(out["notes"]) == OPEN_NOTES:
        lines[0] += f" (the {OPEN_NOTES} most recent sessions; ask for fewer days or one kind to see further back)"
    for n in out["notes"]:
        lines.append(f"\n{(n['date'] or '')[:10]}  {n['title']}  ({n['folder'] or n['kind']}; {n['source']})")
        lines.extend(f"- ({openitems.KIND_NAMES.get(k, k)}) {text}  [{item_id}]" for item_id, text, k in zip(n["ids"], n["items"], n["kinds"]))
    return "\n".join(lines)


@tool(WRITE_SCOPE, title="Close an open item", meta=WIDGET_CALL, annotations=ADD)
def close_open_item(
    item: Annotated[str, Field(description="The item's id from open_items or catch_up, open:xxxxxxxxxxxx.")],
    how: Annotated[Literal["done", "dropped"], Field(description="done: it was done. dropped: decided against, or it no longer applies.")] = "done",
    why: Annotated[str | None, Field(description="One sentence on what they said or did, in their words where possible.")] = None,
) -> str:
    """Take one item off the open list because they say it is done, decided against, or no
    longer applies. Close only what they told you; do not guess that something was done. The
    session note it came from is not changed, and reopen_open_item puts it back."""
    from . import openitems

    try:
        found = openitems.close_by_hand(_settings(), item, how, why or "", by="assistant")
    except (LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from None
    return f"closed ({how}): {found.text}"


@tool(WRITE_SCOPE, title="Reopen an item", annotations=ADD)
def reopen_open_item(item: Annotated[str, Field(description="The id of a closed item, open:xxxxxxxxxxxx.")]) -> str:
    """Put an item back on the open list after it was closed by mistake."""
    from . import openitems

    if not openitems.ITEM_ID.match(item):
        raise ToolError("an open item's id looks like open:0123456789ab")
    return f"{item} is open again" if openitems.Store(_settings()).reopen(item) else f"{item} was not closed"


@tool(WRITE_SCOPE, title="Remember a fact", annotations=ADD, meta=WIDGET_CALL)
def remember(
    fact: Annotated[str, Field(description=config.personal("One standalone sentence, e.g. '{Owner} runs niri on CachyOS.'"))],
    tags: Annotated[list[str] | None, Field(description="Optional topic tags.")] = None,
    replaces: Annotated[str | None, Field(description=(
        "Id of a stored memory this fact corrects, memory:xxxxxxxxxxxx. That memory is retired "
        "(kept, but out of search) and can be restored."))] = None,
    room: Annotated[str | None, Field(description=ROOM_HELP)] = None,
    project: Project = None,
    confidence: Annotated[Literal["confirmed", "inferred"] | None, Field(
        description="Confirmed only for a direct user statement. Use inferred for an interpretation.")] = None,
    category: Category = None,
) -> str:
    """Store one durable fact (a preference, decision, correction, or fact about their setup).
    Give it a category. To correct a stored memory, pass its id in replaces rather than forgetting it."""
    if any(t.startswith(("project:", "confidence:", "category:")) for t in tags or []):
        raise ToolError("use project, confidence and category separately from tags")
    if name := _project(project, room):
        tags = [*(tags or []), f"project:{name}"]
    if confidence:
        tags = [*(tags or []), f"confidence:{confidence}"]
    return _run("remember", {"fact": fact, "tags": tags, "replaces": replaces, "room": room, "category": category})


@tool(FORGET_SCOPE, title="Forget a memory", meta=WIDGET_CALL, annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def forget(source: Annotated[str, Field(description="Memory id, memory:xxxxxxxxxxxx.")]) -> str:
    """Delete one memory by id, with any identical copies of it, for something that should not be
    kept at all. Only memory:* ids.
    To correct a fact, call remember with replaces instead: that keeps the old one restorable."""
    return _run("forget", {"source": source})


@tool(WRITE_SCOPE, title="Rate a search hit", annotations=ADD)
def feedback(
    source: Annotated[str, Field(description="The source id a search hit showed, e.g. memory:0123456789ab or a URL.")],
    helpful: Annotated[bool, Field(description="true if it helped answer; false if it was wrong, out of date or misleading.")],
    query: Annotated[str | None, Field(description="The search it came up for.")] = None,
    why: Annotated[str | None, Field(description="A few words on why, e.g. 'he moved in October'.")] = None,
) -> str:
    """Say whether a search hit helped. Later searches rank that source a little higher or lower;
    relevance still decides. Use it when a hit clearly helped or clearly misled, not for every hit.
    If a memory is simply wrong, also correct it with remember(..., replaces=)."""
    from . import feedback as feedback_mod

    access = get_access_token()
    by = (access.subject or access.client_id) if access else "local"
    try:
        score = feedback_mod.record(_settings(), source, helpful, query=query, why=why, by=by)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return f"noted; {feedback_mod.describe(score)}"


@tool(READ_SCOPE, title="List memories", annotations=READ)
def list_memories(
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    room: Annotated[str | None, Field(description=ROOM_HELP)] = None,
    project: Project = None,
    category: Annotated[CategoryName | None, Field(description="Only memories in this category.")] = None,
    stale: Annotated[bool, Field(description=(
        "Only memories nobody confirmed for too long, the longest unconfirmed first."))] = False,
) -> str:
    """Recent memories grouped by exact text with confidence, category and possible conflicts. Check both
    before correcting. list_categories shows how many each category holds. One marked stale went
    unconfirmed for longer than its category allows: ask the user, then confirm_memory if it still
    holds or remember(..., replaces=) if it changed. stale=true lists only those."""
    if stale and (room or project or category):
        raise ToolError("stale lists all of the user's own stale memories; leave room, project and category out")
    name = _project(project, room)
    return _run("list_memories", {"limit": limit, "room": room, "tag": f"project:{name}" if name else None,
                                  "category": category, "stale": stale})


@tool(WRITE_SCOPE, title="Confirm a memory still holds", annotations=ADD)
def confirm_memory(
    source: Annotated[str, Field(description="Memory id, memory:xxxxxxxxxxxx.")],
) -> str:
    """Say a stored memory is still true today, so it stops being labeled stale. Only when the user
    said so or it was just checked against the real thing; a memory that changed is corrected with
    remember(..., replaces=) instead."""
    from . import freshness

    try:
        at = freshness.verify(_settings(), source)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return f"{source} confirmed {at:%Y-%m-%d}"


@tool(READ_SCOPE, title="List categories", annotations=READ)
def list_categories() -> str:
    """The fixed categories memories are sorted into, with how many memories each holds. Browse one
    with list_memories(category=) or search(category=)."""
    found = categories.counts(_settings())
    return "\n".join(f"{n:>5}  {name}  ({categories.CATEGORIES.get(name, 'no category yet')})"
                     for name, n in found.items() if n or name != categories.NONE)


@tool(WRITE_SCOPE, title="Set a memory's category", annotations=ADD)
def set_category(
    source: Annotated[str, Field(description="Memory id, memory:xxxxxxxxxxxx.")],
    category: Annotated[CategoryName, Field(description=agent_tools.CATEGORY_HELP)],
) -> str:
    """Move one memory (and identical copies of it) to another category, when it sits in the wrong
    one or in none."""
    try:
        categories.assign(_settings(), source, category)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return f"{source} is now in {category}"


@tool(WRITE_SCOPE, title="Create a room", annotations=ADD)
def create_room(
    name: Annotated[str, Field(description="1 to 32 lowercase letters, digits or dashes, e.g. claude.")],
    purpose: Annotated[str | None, Field(description="What the room is for, in a sentence.")] = None,
) -> str:
    """Make a room: a pool of memories kept apart from the user's own, which several assistants
    share by passing room= to search, remember and list_memories. Only the owner can make one."""
    from . import rooms

    access = get_access_token()
    try:
        made = rooms.create(_settings(), name, purpose, by=(access.subject if access else "local"))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    name = rooms.check_name(name)
    return f"room '{name}' created" if made else f"room '{name}' already exists"


@tool(READ_SCOPE, title="List rooms", annotations=READ)
def list_rooms() -> str:
    """Every room, with what it is for and how many memories it holds; rooms shared with this
    account by another say so, and rooms this account shares say with how many."""
    from . import rooms

    found = rooms.listing(_settings())
    if not found:
        return "no rooms yet; create_room makes one"
    return "\n".join(
        f"{r['name']}  {r['memories']} memor{'y' if r['memories'] == 1 else 'ies'}"
        + ("  (shared with you)" if r.get("shared") else "")
        + (f"  (shared with {r['members']} other account{'s' if r['members'] != 1 else ''})" if r.get("members") else "")
        + (f"  {r['purpose']}" if r.get("purpose") else "") for r in found)


def _room_call(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


@tool(WRITE_SCOPE, title="Invite to a room", annotations=ADD)
def invite_to_room(room: Annotated[str, Field(description="One of this account's own rooms.")]) -> str:
    """Make a single-use code, good for 7 days, that lets another recall account join one of this
    account's rooms. Give the code to that person; they pass it to join_room."""
    from . import rooms

    access = get_access_token()
    code, expires = _room_call(rooms.invite, _settings(), _owner_settings(), room,
                               access.subject if access else "local")
    return (f"invite code for room '{rooms.check_name(room)}': {code}\n"
            f"It works once, until {expires:%Y-%m-%d %H:%M} UTC. The other account runs join_room with it.")


@tool(WRITE_SCOPE, title="Join a room", annotations=ADD)
def join_room(
    code: Annotated[str, Field(description="The invite code, rinv_...")],
    as_name: Annotated[str | None, Field(description="The name to know the room by here, when its own name is taken.")] = None,
) -> str:
    """Join another account's room with the invite code they gave. Afterwards pass room= with its
    name to search, remember and list_memories, as with any room."""
    from . import rooms

    name = _room_call(rooms.join, _settings(), _owner_settings(), code, as_name)
    return f"joined; the room is '{name}' here"


@tool(WRITE_SCOPE, title="Leave a room", annotations=ADD)
def leave_room(room: Annotated[str, Field(description="A room another account shared with this one.")]) -> str:
    """Leave a room another account shared. What was written there stays in it."""
    from . import rooms

    return (f"left room '{room}'" if _room_call(rooms.leave, _settings(), room)
            else f"'{room}' is not a room shared with you")


@tool(READ_SCOPE, title="Room members", annotations=READ)
def room_members(room: Annotated[str, Field(description="One of this account's own rooms.")]) -> str:
    """The other accounts that joined one of this account's rooms."""
    from . import rooms

    found = _room_call(rooms.members, _settings(), _owner_settings(), room)
    if not found:
        return f"no other account uses room '{room}'; invite_to_room makes a code"
    return "\n".join(f"{m['who']}" + (f"  joined {m['joined_at']:%Y-%m-%d}" if m.get("joined_at") else "") for m in found)


@tool(WRITE_SCOPE, title="Remove from a room", annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def remove_from_room(
    room: Annotated[str, Field(description="One of this account's own rooms.")],
    member: Annotated[str, Field(description="Who to take out, as room_members shows them: their user id, or owner.")],
) -> str:
    """Take another account out of one of this account's rooms. What they wrote there stays."""
    from . import rooms

    return (f"removed {member} from room '{room}'" if _room_call(rooms.remove_member, _settings(), _owner_settings(), room, member)
            else f"{member} is not a member of room '{room}'")


@tool(READ_SCOPE, title="List sources", annotations=READ)
def list_sources() -> str:
    """Everything saved: each source with title, chunk count, tags, and id."""
    return _run("list_sources", {})


# Local only: it makes this machine fetch any address or read any file path it is given, so an
# online caller could use it to reach local services and files.
@tool(None, title="Save a URL or file", annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True))
def save_url_or_file(
    target: Annotated[str, Field(description="An http(s) URL or an absolute file path on the desktop.")],
    title: Annotated[str | None, Field(description="Override the title.")] = None,
    tags: Annotated[list[str] | None, Field(description="Topic tags.")] = None,
) -> str:
    """Fetch and save a web page, PDF, or local file so it becomes searchable.
    Saving the same URL or path again replaces the earlier copy."""
    return _run("save_source", {"target": target, "title": title, "tags": tags})


@tool(WRITE_SCOPE, title="Save a note", annotations=ADD)
def save_note(
    text: Annotated[str, Field(description="The note, snippet, or summary to keep.")],
    title: Annotated[str, Field(description="A short title.")],
    tags: Annotated[list[str] | None, Field(description="Topic tags.")] = None,
) -> str:
    """Save a piece of text as its own source, e.g. a decision summary or a snippet."""
    try:
        source, n = ingest.ingest_text(_settings(), text, title, tags)
    except (SystemExit, ValueError) as exc:
        raise ToolError(str(exc)) from None
    return f"stored {n} chunk(s) as {source}"


def format_events(rows: list[dict], limit: int) -> str:
    """Compact timeline, newest first. Notifications that share a title (a Claude session's
    progress updates, a feed) fold into one line with a count, the time span, and the latest
    detail; conversations stay separate with a short excerpt."""
    lines: list[tuple] = []           # (latest time, text)
    groups: dict[str, dict] = {}      # notification title -> {first, last, n, detail}
    for r in rows:                    # rows arrive newest first
        at = r["created_at"].astimezone()
        body = r["text"].split("\n", 1)[-1]
        if r["event"]["source"] != "desktop-notification":
            lines.append((at, f"{at:%m-%d %H:%M}  {r['title']}\n    {' / '.join(body.splitlines())[:240]}"))
            continue
        g = groups.get(r["title"])
        if g is None:
            detail = " ".join(body.splitlines()[1:])[:140]
            groups[r["title"]] = {"last": at, "first": at, "n": 1, "detail": detail}
        else:
            g["first"], g["n"] = at, g["n"] + 1
    for title, g in groups.items():
        span = f"{g['last']:%m-%d %H:%M}" if g["n"] == 1 else f"{g['first']:%m-%d %H:%M}-{g['last']:%H:%M}"
        count = f" x{g['n']}" if g["n"] > 1 else ""
        detail = f"  ({'latest: ' if g['n'] > 1 else ''}{g['detail']})" if g["detail"] else ""
        lines.append((g["last"], f"{span}  {title}{count}{detail}"))
    lines.sort(key=lambda x: x[0], reverse=True)
    out = [text for _, text in lines[:limit]]
    if len(lines) > limit:
        out.append(f"... {len(lines) - limit} older line(s) not shown; narrow `since` or raise `limit`")
    return "\n".join(out)


@tool(READ_SCOPE, title="Recent events", annotations=READ)
def recent_events(
    since: Annotated[str, Field(pattern=r"^\d+[mhd]$", description="Window like 90m, 24h, 7d.")] = "24h",
    source: Annotated[Literal["desktop-notification", "hermes"] | None, Field(description="Only this stream.")] = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Max lines after grouping.")] = 40,
) -> str:
    """A timeline of notifications and Hermes conversations, newest first, without a search.
    Repeated notifications fold into one line with a count. For 'what was I doing today' or
    'what did Hermes say earlier'; use search with include_events for a specific topic."""
    rows = ingest.recent_events(_settings(), mstore.parse_since(since), source, 1000)
    if not rows:
        return "no events in that window"
    return format_events(rows, limit)


@tool(READ_SCOPE, title="Machine metrics", annotations=READ)
def metrics_summary(
    since: Annotated[str, Field(pattern=r"^\d+[mhd]$", description="Window like 90m, 24h, 7d.")] = "24h",
    bucket: Literal["minute", "hour", "day"] = "hour",
    host: Annotated[str | None, Field(description="Hostname, e.g. desktop.")] = None,
) -> str:
    """CPU, load, memory and temperature of their machines, averaged per bucket."""
    return _run("metrics_summary", {"since": since, "bucket": bucket, "host": host})


@tool(READ_SCOPE, title="Manual metrics", annotations=READ)
def metrics_manual(
    name: Annotated[str | None, Field(description="e.g. sleep_hours; omit for all.")] = None,
    since: Annotated[str, Field(pattern=r"^\d+[mhd]$")] = "30d",
) -> str:
    """Hand-recorded metrics like sleep_hours or weight_kg."""
    return _run("metrics_manual", {"name": name, "since": since})


@tool(WRITE_SCOPE, title="Record a metric", annotations=ADD)
def record_metric(
    name: Annotated[str, Field(description="snake_case with unit, e.g. sleep_hours, weight_kg.")],
    value: float,
    note: str | None = None,
    at: Annotated[str | None, Field(description="ISO timestamp if not now.")] = None,
) -> str:
    """Record a measurement they state, e.g. 'slept 7 hours' -> sleep_hours=7."""
    return _run("record_metric", {"name": name, "value": value, "note": note, "at": at})


# ----- prompts and resources -------------------------------------------------
# Prompts show up in clients as commands (in Claude Code: /mcp__recall__setup_memory). Resources let
# a client attach a memory or the profile by address, without a tool call.

HOSTS = {
    "claude-code": ("~/.claude/CLAUDE.md (every project) or CLAUDE.md in one project",
                    "For Claude Code the hooks in contrib/claude-hook/ do this better: they bring the profile "
                    "and relevant memories into every prompt and save what each session decided, without the "
                    "model having to remember to call recall. Install them as well if they are not set up."),
    "claude-ai": ("claude.ai's personal preferences (Settings, then Profile), or a Project's instructions", ""),
    "cursor": (".cursor/rules/recall.mdc with `alwaysApply: true` in its front matter, or the global User Rules", ""),
    "codex": ("~/.codex/AGENTS.md (every project) or AGENTS.md in one project",
              "Where Codex runs hooks, the ones in contrib/claude-hook/ (codex-hooks.example.json) do this better, "
              "as they do for Claude Code. Install them as well if they are not set up."),
}

RULES = """\
## Memory (recall)
recall is my personal knowledge base and memory, shared by all my assistants. Use its tools:
- At the start of a session, if you do not already know me, call `profile` once. When the work \
continues something, call `catch_up` to see what my other assistants did lately and left open.
- Before answering about my setup, projects, past decisions or anything I saved, call `search`. \
Time words in the query ("yesterday", "last week") limit it to that window.
- When I state a lasting fact, preference or decision, call `remember` with one standalone sentence.
- When a search hit clearly helped, or was wrong or out of date, call `feedback` with its source id.
- When a stored memory turns out to be wrong or out of date, call `remember` with the corrected fact \
and the old memory's id in `replaces`. Use `forget` only for something that should not be kept at all.
- When I say something on the open list is done or no longer matters, close it with \
`open_items` and `close_open_item`.
- Save pages or notes I ask to keep with `save_note` (or `save_url_or_file` where it is offered).
- Never put passwords, keys or tokens in recall: `remember` refuses them, and they belong in the vault."""


def prompt(scope: str = READ_SCOPE, **options):
    def register(fn):
        PROMPTS.append((fn, scope, options))
        return mcp.prompt(**options)(fn)
    return register


def resource(uri: str, scope: str = READ_SCOPE, **options):
    def register(fn):
        RESOURCES.append((fn, scope, {"uri": uri, **options}))
        return mcp.resource(uri, **options)(fn)
    return register


@prompt(title="Set up recall memory")
def setup_memory(
    host: Annotated[Literal["claude-code", "claude-ai", "cursor", "codex"], Field(
        description="Where the rules go: claude-code, claude-ai, cursor or codex.")] = "claude-code",
) -> str:
    """Standing rules that tell an assistant when to read and save recall memory, and where they go."""
    where, note = HOSTS[host]
    steps = (f"Add the memory rules below to {where}. Keep everything already there; if a section "
             f"\"## Memory (recall)\" exists, replace only that section. If you cannot write that file "
             f"yourself, show me the rules and say where to paste them.")
    return "\n\n".join(part for part in (steps, note, RULES) if part)


@prompt(name="catch_up", title="Catch up")
def catch_up_prompt(
    days: Annotated[int, Field(ge=1, le=60, description="How far back to look.")] = 7,
) -> str:
    """Start a session where the last ones stopped: the profile and recent sessions, with what is still open."""
    from . import serve

    text = serve.catch_up(_settings(), days, with_profile=True)
    return (f"Here is what recall has on me and on my assistants' last {days} days of work. Read it, then tell me "
            f"in a few lines where things stand and what is still open, most pressing first.\n\n{text}")


@prompt(title="What do you know about")
def what_do_you_know(
    topic: Annotated[str, Field(description="A person, project, tool or question.")],
) -> str:
    """Everything recall has on one topic, summarized."""
    found = _run("search_knowledge", {"query": topic, "limit": 8, "max_chars": EXCERPT_CHARS})
    return (f"Summarize what recall knows about \"{topic}\" from the search results below. Say which parts "
            f"come from memories and which from saved notes or pages, give dates where they matter, and point "
            f"out anything that looks out of date or contradictory.\n\n{found}")


@resource("memory://{id}", name="memory", title="One memory", mime_type="text/plain",
          description="A memory by its id without the memory: prefix, e.g. memory://0123456789ab.")
def memory_resource(id: str) -> str:
    from .agent import memory

    source = f"memory:{id}"
    if not memory.MEMORY_ID.match(source):
        raise ResourceError("a memory's address looks like memory://0123456789ab")
    row = memory.get(_settings(), source)
    if row is None:
        raise ResourceError(f"no memory {source}")
    tags = [t for t in row.get("tags") or [] if t != memory.MEMORY_TAG]
    head = f"{source}  stored {row['created_at']:%Y-%m-%d}" + (f"  tags: {', '.join(tags)}" if tags else "")
    lines = [head, "", row["text"]]
    if old := memory.replaced(row):
        lines += ["", f"It replaced {old}."]
    if stamp := row.get("retired"):
        by = f", replaced by {stamp['by']}" if stamp.get("by") else ""
        lines += ["", f"Retired {stamp['at']:%Y-%m-%d}: {stamp.get('why') or 'no reason given'}{by}. "
                      f"It is out of search; `recall learned --restore {source}` brings it back."]
    return "\n".join(lines)


@resource("recall://profile", name="profile", title="Who the user is", mime_type="text/plain",
          description="The standing profile recall keeps for all the user's assistants.")
def profile_resource() -> str:
    return profile()


def main() -> None:
    mcp.run()


# ----- vault: online only --------------------------------------------------

VAULT_TEXT_CHARS = 20_000


def _vault_entry(query: str) -> dict:
    s = _settings()
    if query.startswith("vault:"):
        entry = vault.get_by_source(s, query)
        if entry is None:
            raise ToolError(f"no vault entry {query}")
        return entry
    hits = vault.find(s, query, limit=1)
    if not hits:
        raise ToolError("the vault is empty or nothing matches")
    return hits[0]


class VaultApproval(BaseModel):
    approve: bool = Field(description="Allow this one vault operation?")


def _list_approval() -> Elicit[VaultApproval]:
    return Elicit("Show your encrypted vault's entry titles and file details in this chat?", VaultApproval)


def _open_approval(query: str) -> Elicit[VaultApproval]:
    if not query.strip():                           # refuse before asking anyone to approve nothing
        raise ToolError("name a vault entry")
    return Elicit(f"Decrypt and share the matching vault entry with this chat? Request: {query!r}", VaultApproval)


def _save_approval(title: str, text: str) -> Elicit[VaultApproval]:
    if not title.strip() or not text.strip():
        raise ToolError("a vault entry needs a title and some text")
    return Elicit(f"Store a new encrypted entry in your vault? Title: {title!r}", VaultApproval)


def _require_approval(approval: VaultApproval) -> None:
    if not approval.approve:
        raise ToolError("vault access declined")


@tool(READ_SCOPE, online_only=True, title="List vault entries", annotations=READ)
def vault_list(approval: Annotated[VaultApproval, Resolve(_list_approval)]) -> str:
    """Titles of the encrypted vault entries (IDs, documents, account details), newest first.
    Only titles and notes; nothing is decrypted."""
    _require_approval(approval)
    rows = vault.list_entries(_settings())
    if not rows:
        return "the vault is empty"
    return "\n".join(
        f"{r['source']}  {r['created_at']:%Y-%m-%d}  {r['title']}  ({(r.get('vault') or {}).get('filename') or 'text'}, "
        f"{(r.get('vault') or {}).get('size', 0):,} bytes)" for r in rows)


@tool(READ_SCOPE, online_only=True, title="Open a vault entry", annotations=READ)
def vault_get(
    approval: Annotated[VaultApproval, Resolve(_open_approval)],
    query: Annotated[str, Field(description="Title words, or an exact vault:xxxxxxxxxxxx id from vault_list.")],
) -> str:
    """Decrypt one vault entry and return its text. Use only when the user asks for what it holds."""
    _require_approval(approval)
    if not query.strip():
        raise ToolError("name a vault entry")
    entry = _vault_entry(query.strip())
    try:
        data, text = vault.decrypt(entry)
    except vault.NoKey:
        raise ToolError("the vault key is not set up on this server") from None
    except SystemExit as exc:
        raise ToolError(str(exc)) from None
    v = entry["vault"]
    head = f"{entry['title']}  [{entry['source']}, {v.get('filename') or 'text'}, {v['size']:,} bytes, {v['content_type']}]"
    if not text:
        return f"{head}\nThis entry is a file with no text to show; open it on the desktop with `recall vault get {entry['source']} --out <file>`."
    more = f"\n[... {len(text) - VAULT_TEXT_CHARS:,} more characters ...]" if len(text) > VAULT_TEXT_CHARS else ""
    return f"{head}\n\n{text[:VAULT_TEXT_CHARS]}{more}"


@tool(WRITE_SCOPE, online_only=True, title="Save to the vault", annotations=ADD)
def vault_save(
    approval: Annotated[VaultApproval, Resolve(_save_approval)],
    title: Annotated[str, Field(description="How they will look for it, e.g. 'Passport number'. Stored in plain text.")],
    text: Annotated[str, Field(description="The secret content. Stored encrypted only.")],
    note: Annotated[str | None, Field(description="Extra searchable words. Stored in plain text, so nothing secret.")] = None,
) -> str:
    """Encrypt and store a piece of text in the vault, when the user asks to keep something sensitive."""
    _require_approval(approval)
    if not title.strip() or not text.strip():
        raise ToolError("a vault entry needs a title and some text")
    try:
        source = vault.store(_settings(), text.encode(), None, "text/plain", title.strip(), note, create_key=False)
    except vault.NoKey:
        raise ToolError("the vault key is not set up on this server") from None
    except SystemExit as exc:
        raise ToolError(str(exc)) from None
    return f"stored {source} ({title.strip()})"
