"""From a message to the searches that find what recall holds on it.

A message typed to an assistant is not a search query. "think the layout could be more like
that other site? the way it finds things feels lacking too" names two subjects and neither by
name: the subject is the project the session runs in. Searched as it stands it scores under
the bar and nothing is recalled, while "recall web app layout" finds the note at once. So
before `recall serve` answers `context`, the message becomes one to three searches.

Two ways, the second only when it is turned on:

1. Plain (always). The whole message is searched as before. When the session runs in a project
   folder that the message does not name, the folder's name goes in front ("recall project: ...").
   A message that holds two or more subjects (several sentences, "and also", "separately") is
   also searched one part at a time, so one subject does not drown the other.

2. A model (RECALL_REWRITE_MODEL, off unless set). A small model reads the message, the one
   before it, the folder and recall's profile, and writes up to two more searches: one per
   subject, in the words a note would use ("the speaker" becomes the device's name). They are
   run next to the message as typed. When it finds that the message names nothing a note could
   cover ("rename that variable"), nothing is searched at all. It gets RECALL_REWRITE_TIMEOUT seconds (default 1.5); a slow
   call, an error or a refusal falls back to the plain way, so a prompt never waits on it.
   Turning it on sends each message to that model's API, which is why an instance that must
   keep its conversations to itself leaves it off. One caller can stay out while the rest use
   it: a `context` request with "rewrite": false, and every request on `recall serve`'s plain
   socket, is searched the plain way.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable

MAX_QUERIES = 3
MAX_CHARS = 300          # of one search
PART_WORDS = 3           # a part shorter than this names no subject by itself
PROFILE_CHARS = 6_000    # of the profile shown to the model

# Where one subject ends and the next begins: the end of a sentence, or words that change it.
_SPLIT = re.compile(
    r"(?<=[.?!;])\s+"
    r"|\s*,?\s*\b(?:and also|also,|separately|while you(?:'| a)re at it|on another note|another thing|one more thing)\b\s*,?\s*",
    re.IGNORECASE)

_LEAD = re.compile(r"^(?:(?:and|also|plus|then|separately)\b[\s,]*)+", re.IGNORECASE)     # "also, the backup..." is about the backup


def project_name(folder: str) -> str:
    """The project a session runs in, from its folder: "recall" for ~/Projects/recall. Nothing
    for the home folder itself, which is every project at once."""
    path = (folder or "").strip().rstrip("/")
    if not path or path in ("~", os.path.expanduser("~")):
        return ""
    name = path.rsplit("/", 1)[-1]
    return "" if name.startswith(".") or name == "~" else name


def _named(query: str, name: str) -> str:
    if not name or re.search(rf"\b{re.escape(name)}\b", query, re.IGNORECASE):
        return query
    return f"{name} project: {query}"


def parts(query: str) -> list[str]:
    """The subjects of a message, when it holds more than one."""
    found = [_LEAD.sub("", p.strip(" ,;")) for p in _SPLIT.split(query)]
    found = [p for p in found if len(p.split()) >= PART_WORDS]
    return found if len(found) > 1 else []


def _clean(queries: list[str]) -> list[str]:
    out: list[str] = []
    for q in queries:
        q = " ".join(str(q).split())[:MAX_CHARS]
        if q and q.lower() not in (o.lower() for o in out):
            out.append(q)
    return out[:MAX_QUERIES]


def plain(query: str, folder: str = "") -> list[str]:
    name = project_name(folder)
    return _clean([_named(q, name) for q in [query, *parts(query)]])


# ----- the model ---------------------------------------------------------------

SYSTEM = """You write search queries for one person's private knowledge base. It holds notes their \
assistants keep about them: their computers, phone and other devices, their projects, the tools and \
services they use, decisions they made, how they like to work, and records of past work sessions.

You are given the message they just typed to an assistant, the message before it (may be empty), \
and the folder the session runs in. The message is also searched exactly as typed, so your searches \
add what its wording lacks.

- Write at most two searches, one per distinct subject in the message. Most messages need one.
- Each search stands alone: a short phrase in the words a note on that subject would use. Keep the \
message's own key words (the thing named, what is wrong with it). Resolve "it", "that", "this", \
"here" from the message before, or from the folder's project name when the folder is a project \
and not the home folder.
- Where the profile below gives the name of a thing the message refers to (a device, an app, a \
service), add that name. Never bring in a project or tool the message does not refer to.
- Add nothing you were not given. Do not answer the message.
- Return no searches when the message names nothing personal notes could cover: a generic request \
about code or text in front of the assistant (rename this, explain that function, make it shorter), \
general knowledge, or small talk. When unsure whether notes could help, write the search."""

SCHEMA = {
    "type": "object",
    "properties": {"queries": {"type": "array", "items": {"type": "string"}}},
    "required": ["queries"],
    "additionalProperties": False,
}

_client = None
_no_thinking_switch = False     # set once a model refuses `thinking: disabled`


def model_name() -> str:
    return os.environ.get("RECALL_REWRITE_MODEL", "").strip()


def _timeout() -> float:
    try:
        return min(max(float(os.environ.get("RECALL_REWRITE_TIMEOUT", "1.5")), 0.2), 10.0)
    except ValueError:
        return 1.5


def _ask(model: str, system: str, prompt: str) -> str | None:
    """One short call; None when it did not end in an answer."""
    global _client, _no_thinking_switch
    import anthropic

    if _client is None:
        _client = anthropic.Anthropic(max_retries=0)        # a prompt is waiting: one try, no backoff
    request = {
        "model": model, "max_tokens": 400, "system": system,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    }
    client = _client.with_options(timeout=_timeout())
    try:
        if _no_thinking_switch:
            response = client.messages.create(**request)
        else:
            try:
                response = client.messages.create(**request, thinking={"type": "disabled"})
            except anthropic.BadRequestError:               # a model whose thinking cannot be turned off
                _no_thinking_switch = True
                response = client.messages.create(**request)
    except anthropic.APIError as exc:                       # timeouts and connection errors included
        print(f"query rewriting skipped ({type(exc).__name__})", file=sys.stderr)
        return None
    if response.stop_reason != "end_turn":                  # a refusal, or cut off
        return None
    return next((b.text for b in response.content if b.type == "text"), None)


def with_model(query: str, previous: str = "", folder: str = "", profile: str = "",
               ask: Callable[[str, str, str], str | None] | None = None) -> list[str] | None:
    """The model's searches, [] when it found nothing to search for, None when it gave no usable answer."""
    model = model_name()
    if not model and ask is None:
        return None
    system = SYSTEM + (f"\n\nWhat is known about them (their profile):\n{profile.strip()[:PROFILE_CHARS]}" if profile.strip() else "")
    prompt = json.dumps({"folder": folder or "(none)", "message_before": previous, "message": query}, ensure_ascii=False)
    text = (ask or _ask)(model, system, prompt)
    if not text:
        return None
    try:
        found = json.loads(text)["queries"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(found, list) or not all(isinstance(q, str) for q in found):
        return None
    return _clean(found)


def queries(query: str, previous: str = "", folder: str = "", whole: str | None = None,
            profile: Callable[[], str] | None = None,
            ask: Callable[[str, str, str], str | None] | None = None, model: bool = True) -> list[str]:
    """What to search for; nothing when a model judged that the message names nothing recall could hold.

    `whole` is the message already joined with the one before it (a short follow-up): it is
    searched as one and not taken apart again. With a model, the message as typed stays the
    first search and the model's come after it: its words find what the message did not name,
    and the message's own words find what the model left out. `profile` is only called when a
    model is asked. `model=False` is the plain way whatever is set: the caller's messages are
    not to leave this machine."""
    name = project_name(folder)
    typed = _named(whole or query, name)
    if model and (model_name() or ask is not None):
        found = with_model(query, previous, folder, profile() if profile else "", ask)
        if found is not None:
            return _clean([typed, *found]) if found else []
    if whole and whole != query:
        return _clean([typed])
    return plain(query, folder)
