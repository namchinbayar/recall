"""Put everyday prompts through recall's `context` the way the Claude Code hook does, and report
how often the expected note comes back and how often an unrelated prompt gets nothing. Read-only.

`recall eval` asks questions; this asks what people type to an assistant ("the speaker chimes
again"), which is what the rewrite model (RECALL_REWRITE_MODEL) is for. The prompt set is
personal, so it lives outside the repository, by default in ~/.config/recall/prompts.toml:

    [[case]]
    folder = "~/Projects/shop"            # optional: the folder the session runs in
    previous = "..."                      # optional: the message before this one
    q = "the checkout page feels slow"
    expect = ["*/shop-performance.md"]    # source globs, any one counts; all = true wants each
                                          # an empty list: recall should add nothing

Run it with recall's own Python and settings, once as it is set and once with the model off:

    python contrib/prompt-eval/prompt_eval.py [FILE] [--label NAME] [--out FILE] [--only TEXT] [-v]
    RECALL_REWRITE_MODEL= python contrib/prompt-eval/prompt_eval.py

A run with the model on differs a little from the next one (the model's searches are not the
same each time, and a slow call falls back to the plain way), so compare several.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

from recall import config, serve

HOOK = {"limit": 4, "min_score": 0.55, "max_chars": 400, "include_events": True,
        "exclude_tags": ["desktop-notification", "digest"]}


def at_hand(cwd: str) -> list[str]:
    home = str(Path.home())
    return [] if not cwd or cwd == home else [f"file:{cwd}/"]


def ask(settings, case: dict) -> tuple[dict, float]:
    cwd = os.path.expanduser(case.get("folder", "~"))
    req = {"op": "context", "query": case["q"], **HOOK, "session_id": "prompt-eval", "seen": [],
           "previous": case.get("previous", ""), "folder": cwd.replace(str(Path.home()), "~")}
    if away := at_hand(cwd):
        req["exclude_sources"] = away
    for attempt in range(6):
        start = time.monotonic()
        try:
            return serve.context(settings, req), time.monotonic() - start
        except BaseException as exc:  # the Voyage client raises on its rate limit; wait it out
            if isinstance(exc, KeyboardInterrupt) or "rate" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(25)
    raise RuntimeError("unreachable")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("file", nargs="?", default=os.path.expanduser("~/.config/recall/prompts.toml"))
    p.add_argument("--pool", type=int)
    p.add_argument("--label", default="run")
    p.add_argument("--out")
    p.add_argument("--only")
    p.add_argument("-v", action="store_true")
    a = p.parse_args()
    if a.pool:
        serve.POOL = a.pool
    cases = tomllib.loads(Path(a.file).read_text())["case"]
    if a.only:
        cases = [c for c in cases if a.only in c["q"]]
    settings = config.load()
    rows, times = [], []
    for case in cases:
        reply, took = ask(settings, case)
        times.append(took)
        got = [(i["source"], i["score"]) for i in reply.get("items", [])]
        want = case["expect"]
        matched = [w for w in want if any(fnmatchcase(s, w) for s, _ in got)]
        strict = case.get("strict")
        if not want:
            ok = not got
        elif case.get("all"):
            ok = len(matched) == len(want)
        else:
            ok = bool(matched)
        exact = ok if not strict or not want else any(fnmatchcase(s, w) for s, _ in got for w in strict)
        rows.append({"q": case["q"], "ok": ok, "exact": exact, "quiet": not want, "got": got, "took": round(took, 2),
                     "queries": reply.get("queries")})
        mark = "ok  " if ok else "MISS"
        if a.v or not ok:
            print(f"{mark} {case['q'][:88]}")
            for s, score in got:
                print(f"       {score:.2f}  {s.split('/')[-1][:70]}")
            if reply.get("queries"):
                print(f"       queries: {reply['queries']}")
    recall_rows = [r for r in rows if not r["quiet"]]
    quiet_rows = [r for r in rows if r["quiet"]]
    summary = {
        "label": a.label, "pool": serve.POOL,
        "recalled": sum(r["ok"] for r in recall_rows), "of": len(recall_rows),
        "exact": sum(r["exact"] for r in recall_rows),
        "quiet": sum(r["ok"] for r in quiet_rows), "quiet_of": len(quiet_rows),
        "items_per_prompt": round(statistics.mean(len(r["got"]) for r in recall_rows), 2) if recall_rows else 0,
        "median_s": round(statistics.median(times), 2), "p90_s": round(sorted(times)[int(len(times) * 0.9) - 1], 2),
        "max_s": round(max(times), 2),
    }
    print(json.dumps(summary))
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "rows": rows}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
