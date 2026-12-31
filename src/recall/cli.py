"""recall command line."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Annotated

import typer
from pymongo.errors import OperationFailure
from voyageai.error import RateLimitError

from . import config, db, ingest, search
from . import doctor as doctor_mod
from . import sessions as sessions_mod
from . import sync as sync_mod
from .metrics.cli import app as metrics_app
from .agent.chat import CALL_ERRORS, Session
from . import helptext
from .vault_cli import app as vault_app
from .stream.cli import app as stream_app

app = typer.Typer(
    help="Personal knowledge base on MongoDB Atlas with semantic search.",
    no_args_is_help=True,
)

app.add_typer(metrics_app, name="metrics")
app.add_typer(vault_app, name="vault")
app.add_typer(stream_app, name="stream")

Tags = Annotated[list[str] | None, typer.Option("--tag", "-t", help="Tag (repeatable).")]


@app.command(name="help")
def help_cmd() -> None:
    """Cheat sheet of everyday commands."""
    typer.echo(helptext.TEXT)


@app.command()
def init() -> None:
    """Create the vector search index on the chunks collection."""
    settings = config.load()
    typer.echo(db.ensure_indexes(settings))


@app.command()
def add(
    target: Annotated[str, typer.Argument(help="URL, file path, or '-' for stdin.")],
    title: Annotated[str | None, typer.Option("--title", help="Override the title.")] = None,
    tags: Tags = None,
) -> None:
    """Ingest a URL, file, or stdin. Re-adding the same source replaces it."""
    settings = config.load()
    source, n = ingest.ingest(settings, target, title=title, tags=tags)
    typer.echo(f"stored {n} chunk(s) from {source}")


@app.command(name="search")
def search_cmd(
    query: Annotated[str, typer.Argument(help="What are you looking for?")],
    limit: Annotated[int, typer.Option("--limit", "-n")] = 5,
    tags: Tags = None,
    full: Annotated[bool, typer.Option("--full", help="Print whole chunks.")] = False,
    events: Annotated[bool, typer.Option("--events", "-e", help="Include stream events (notifications, Hermes).")] = False,
    since: Annotated[str | None, typer.Option("--since", help="From this date on, YYYY-MM-DD.")] = None,
    until: Annotated[str | None, typer.Option("--until", help="Up to and including this date, YYYY-MM-DD.")] = None,
) -> None:
    """Semantic search across everything stored (events only with --events or a --tag).
    Time words ("yesterday", "last week", "in October") limit it to that window."""
    from .agent.tools import day_bound

    settings = config.load()
    try:
        hits = search.search(settings, query, limit=limit, tags=tags, include_events=events, when=True,
                             since=day_bound(since), until=day_bound(until, end=True))
    except OperationFailure as exc:
        if "HostUnreachable" in str(exc) or exc.code == 6:
            raise SystemExit(
                "search is not ready yet: the Atlas search process or index is "
                "still starting. Give it a minute and try again."
            )
        raise
    if hits.window:
        typer.secho(f"time window: {hits.window.describe()}", fg="bright_black")
    if not hits:
        typer.echo("no results")
        raise typer.Exit()

    for i, hit in enumerate(hits, 1):
        tag_str = f"  [{', '.join(hit.tags)}]" if hit.tags else ""
        day = f"  {hit.created_at.astimezone():%Y-%m-%d}" if hit.created_at else ""
        typer.secho(f"{i}. {hit.title}  ({hit.score:.3f}){day}{tag_str}", bold=True)
        typer.secho(f"   {hit.source} #{hit.chunk_index}", fg="bright_black")
        body = hit.text if full else textwrap.shorten(hit.text, 300, placeholder=" ...")
        typer.echo(textwrap.indent(body, "   "))
        typer.echo()


@app.command(name="eval")
def eval_cmd(
    file: Annotated[Path | None, typer.Option("--file", help="Question set (default ~/.config/recall/eval.toml).")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="How many results count as found.")] = 5,
    no_rerank: Annotated[bool, typer.Option("--no-rerank", help="Rank by retrieval order alone.")] = False,
    pool: Annotated[int | None, typer.Option("--pool", help="Candidates the reranker reads.")] = None,
    save: Annotated[bool, typer.Option("--save", help="Keep this run as the baseline later runs are compared with.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="List every question, not only the ones that went wrong.")] = False,
) -> None:
    """Ask every question in the question set and report how often search found the answer."""
    from . import evals

    cases = evals.load(file)
    settings = config.load()
    rerank = not no_rerank and bool(settings.rerank_model)
    how = {"limit": limit, "rerank": settings.rerank_model if rerank else None, "pool": pool, "model": settings.voyage_model,
           "stored": settings.doc_model, "rerank_on": settings.rerank_backend if rerank else None}
    models = settings.voyage_model + (f" (stored: {settings.doc_model})" if settings.doc_model != settings.voyage_model else "")
    typer.secho(f"{len(cases)} questions, top {limit}, embeddings {models}, "
                f"rerank {how['rerank'] or 'off'}" + (f" on {how['rerank_on']}" if rerank else "")
                + (f", pool {pool}" if pool else ""), fg="bright_black")

    ignore = evals.load_ignore(file)

    def ask(case: evals.Case) -> list:
        return search.search(settings, case.q, limit=limit + len(ignore), tags=list(case.tags) or None,
                             include_events=case.events, rerank=rerank, pool=pool, when=True)

    with typer.progressbar(length=len(cases), label="asking") as bar:
        outcomes = evals.run(cases, ask, evals.stored_sources(settings), progress=lambda i: bar.update(1),
                             ignore=ignore, limit=limit)
    baseline = evals.load_baseline()
    for line in evals.report(outcomes, limit, baseline, verbose):
        typer.echo(line)
    if not rerank:
        typer.secho("without the reranker a score is a place in the list, not relevance: "
                    "ignore the quiet questions in this run", fg="bright_black")
    if save:
        evals.save_baseline(evals.snapshot(outcomes, how))
        typer.secho(f"saved as the baseline ({evals.BASELINE})", fg="bright_black")
    elif baseline is None:
        typer.secho("no baseline yet: run it again with --save to keep this one", fg="bright_black")


@app.command()
def reembed(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Only count what would be embedded again.")] = False,
) -> None:
    """Embed again what was stored with another model than VOYAGE_DOCUMENT_MODEL (or VOYAGE_MODEL)."""
    from . import embed

    settings = config.load()
    count, chars = embed.reembed(settings, dry_run=True)
    typer.echo(f"{count} chunks ({chars:,} characters) were stored with another model than {settings.doc_model}")
    if dry_run or not count:
        return
    with typer.progressbar(length=count, label="embedding") as bar:
        done, _ = embed.reembed(settings, progress=bar.update)
    typer.echo(f"{done} chunks now use {settings.doc_model}; vault entries keep the model they were stored with")


@app.command(name="list")
def list_cmd() -> None:
    """List stored sources."""
    settings = config.load()
    rows = ingest.list_sources(settings)
    if not rows:
        typer.echo("nothing stored yet")
        raise typer.Exit()
    for row in rows:
        tag_str = f"  [{', '.join(row['tags'])}]" if row.get("tags") else ""
        typer.echo(f"{row['chunks']:>4}  {row['title']}{tag_str}")
        typer.secho(f"      {row['_id']}", fg="bright_black")


def _api_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0][:200]}"


@app.command()
def ask(
    question: Annotated[str, typer.Argument()],
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Hide tool calls.")] = False,
    no_save: Annotated[bool, typer.Option("--no-save", help="Do not store the session.")] = False,
) -> None:
    """One question to the agent, with tools."""
    settings = config.load()
    session = Session.start(settings, show_tools=not quiet)
    try:
        session.turn(question)
    except CALL_ERRORS as exc:
        raise SystemExit(f"the model call failed: {_api_error(exc)}") from None
    if not no_save:
        session.save()


@app.command()
def chat(
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Hide tool calls.")] = False,
    no_save: Annotated[bool, typer.Option("--no-save", help="Skip the memory wrap-up and session save.")] = False,
) -> None:
    """Interactive conversation with the agent. Ctrl-D or /quit to end."""
    settings = config.load()
    session = Session.start(settings, show_tools=not quiet)
    typer.secho(f"recall chat  ({session.model}, effort {session.effort}). Ctrl-D or /quit to end.", fg="bright_black")
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            typer.echo()
            break
        if not line:
            continue
        if line in ("/quit", "/exit", "/q"):
            break
        typer.echo()
        try:
            session.turn(line)
        except KeyboardInterrupt:
            typer.echo("\n[interrupted]")
        except CALL_ERRORS as exc:   # the chat goes on; what was said so far is kept
            typer.echo(f"\n[the model call failed: {_api_error(exc)}]")
    if not no_save and session.messages:
        typer.secho("\nwrapping up...", fg="bright_black")
        try:
            session.wrap_up()
            typer.secho("session saved", fg="bright_black")
        except (*CALL_ERRORS, KeyboardInterrupt) as exc:
            session.save()      # no summary and no last memories, but the conversation is not lost
            why = "interrupted" if isinstance(exc, KeyboardInterrupt) else _api_error(exc)
            typer.secho(f"session saved without a wrap-up ({why})", fg="bright_black")


@app.command(name="sync")
def sync_cmd(
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show what would change, change nothing.")] = False,
    prune: Annotated[bool, typer.Option("--prune", help="Also remove files whose watch entry left sync.toml.")] = False,
    loop: Annotated[bool, typer.Option("--loop", help="Keep running and re-check on an interval.")] = False,
    interval: Annotated[int, typer.Option("--interval", help="Seconds between checks with --loop.")] = 60,
    config_path: Annotated[Path | None, typer.Option("--config", help="Sync config (default ~/.config/recall/sync.toml).")] = None,
) -> None:
    """Save new and changed files from the folders in sync.toml; remove the ones that are gone."""
    settings = config.load()
    if loop:
        sync_mod.run_loop(settings, interval, config_path, typer.echo, prune)
        return
    todo = sync_mod.plan(sync_mod.load(config_path), sync_mod.stored(settings))
    for line in sync_mod.report(todo):
        typer.echo(line)
    gone = len(todo.remove) + (len(todo.orphans) if prune else 0)
    if dry_run:
        typer.echo(f"dry run: {len(todo.save)} to save, {gone} to remove, {todo.unchanged} unchanged, {len(todo.skipped)} skipped")
        return
    saved, removed, failed = sync_mod.apply(settings, todo, prune)
    for path, why in failed:
        typer.echo(f"  failed   {path}  ({why})")
    typer.echo(f"sync: {saved} saved, {removed} removed, {todo.unchanged} unchanged, {len(todo.skipped)} skipped"
               + (f", {len(failed)} failed" if failed else ""))
    if failed:
        raise typer.Exit(1)


@app.command(name="sessions")
def sessions_cmd(
    since: Annotated[str | None, typer.Option("--since", help="Also take sessions last changed since then: 36h, 30d, or 2026-10-01.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show what would be summarized and the estimated cost.")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="At most this many sessions in one run.")] = None,
    idle: Annotated[int, typer.Option("--idle", help="Minutes a transcript must be quiet before it is summarized.")] = sessions_mod.IDLE_MINUTES,
    loop: Annotated[bool, typer.Option("--loop", help="Keep running and re-check on an interval.")] = False,
    interval: Annotated[int, typer.Option("--interval", help="Seconds between checks with --loop.")] = 300,
) -> None:
    """Save a short note (done, decided, still open) for each finished Claude Code session."""
    from datetime import datetime, timezone

    settings = config.load()
    if loop:
        sessions_mod.run_loop(settings, interval, idle, typer.echo)
        return
    now = datetime.now(timezone.utc)
    start = sessions_mod.parse_since(since, now) if since else None
    if dry_run:
        state = sessions_mod.load_state()
        todo = sessions_mod.plan(sessions_mod.candidates(), state,
                                 start or datetime.fromisoformat(state.get("start", now.isoformat())), now, idle)
        import os
        model = os.environ.get("RECALL_SUMMARY_MODEL") or os.environ.get("RECALL_MODEL", "claude-opus-5-5")
        todo.due = todo.due[:limit]
        n, tokens, cost = sessions_mod.estimate(todo, state, model)
        price = "" if cost is None else f", about ${cost:.2f} on {model}"
        typer.echo(f"dry run: {len(todo.due)} quiet session(s) to read, {n} with enough said to summarize "
                   f"(about {tokens:,} tokens in{price}); {len(todo.active)} still active, "
                   f"{todo.unchanged} unchanged, {todo.older} older than the cutoff")
        return
    summarize, usage, model = sessions_mod.make_summarizer()
    counts = sessions_mod.run_pass(settings, summarize, typer.echo, start, idle, limit)
    done = ", ".join(f"{n} {what}" for what, n in sorted(counts.items())) or "nothing to do"
    typer.echo(f"sessions: {done} ({usage['calls']} model call(s), {usage['input']:,} tokens in, {usage['output']:,} out, {model})")
    if counts.get("failed"):
        raise typer.Exit(1)


@app.command(name="open")
def open_cmd(
    days: Annotated[int, typer.Option("--days", help="How far back to look for open items.")] = 14,
    kind: Annotated[str | None, typer.Option("--kind", help="Only one kind: step, todo, waiting, check or idea.")] = None,
    everything: Annotated[bool, typer.Option("--all", help="Also the unverified caveats and ideas older than a week.")] = False,
    closed: Annotated[bool, typer.Option("--closed", help="List the latest closures: what was settled, by which session, and why.")] = False,
    done: Annotated[str | None, typer.Option("--done", help="Close one item by hand (its open:… id).")] = None,
    why: Annotated[str | None, typer.Option("--why", help="With --done: the reason to record.")] = None,
    reopen: Annotated[str | None, typer.Option("--reopen", help="Put a closed item back on the list.")] = None,
    settle: Annotated[bool, typer.Option("--settle", help="Ask which open items the session notes since --since settled.")] = False,
    since: Annotated[str, typer.Option("--since", help="With --settle: notes since then, 36h, 30d or 2026-10-01.")] = "3d",
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="With --settle: how many notes would be asked about, and the estimated cost.")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="With --settle: at most this many notes.")] = None,
) -> None:
    """What sessions left open and no later session settled. The sessions service keeps it current."""
    from datetime import datetime, timezone

    from . import openitems, serve

    settings = config.load()
    store = openitems.Store(settings)
    now = datetime.now(timezone.utc)
    if reopen:
        typer.echo(f"{reopen} is open again" if store.reopen(reopen) else f"{reopen} was not closed")
        return
    if done:
        try:
            item = openitems.close_by_hand(settings, done, "done", why or "", "hand", store, now)
        except (LookupError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
        typer.echo(f"closed: {item.text}")
        return
    if settle:
        start = sessions_mod.parse_since(since, now)
        if dry_run:
            unsorted = openitems.classify_pending(settings, store, None, start, typer.echo, now, limit)
            typer.echo(f"dry run: {unsorted['items']} item(s) in {unsorted['asked']} note(s) to sort by kind "
                       f"(about {int(unsorted['chars'] / openitems.CHARS_PER_TOKEN):,} tokens in)")
            counts = openitems.settle_pending(settings, store, None, start, typer.echo, now, limit)
            model = openitems_model()
            price = sessions_mod.PRICES.get(model)
            tokens = int(counts["chars"] / openitems.CHARS_PER_TOKEN) + counts["asked"] * openitems.REVIEW_TOKENS
            cost = "" if price is None else f", about ${(tokens * price[0] + counts['asked'] * openitems.REPLY_TOKENS * price[1]) / 1e6:.2f} on {model}"
            typer.echo(f"dry run: {counts['asked']} note(s) to ask about (about {tokens:,} tokens in{cost}); "
                       f"{counts['nothing']} with no earlier open item to settle; "
                       f"{counts['reworded']} closure(s) to carry to a reworded item")
            return
        settler = openitems.Settler(settings)
        counts = settler.run(typer.echo, start, limit)
        typer.echo(f"open items: {counts['closed']} closed by {counts['asked']} note(s), {counts['reworded']} kept closed after a rewrite, "
                   f"{counts['nothing']} with nothing to settle, "
                   f"{counts['failed']} failed; {counts['sorted']} sorted by kind ({settler.usage['calls']} model call(s), "
                   f"{settler.usage['input']:,} tokens in, {settler.usage['output']:,} out, {settler.model})")
        if counts["failed"] or counts["sort_failed"]:
            raise typer.Exit(1)
        return
    if closed:
        rows = store.recent(40)
        if not rows:
            typer.echo("nothing was closed yet")
        for r in rows:
            by = {"hand": "by hand", "app": "in the app", "assistant": "through an assistant"}.get(r.get("closed_by"), r.get("closed_by", "?"))
            typer.secho(f"{r['closed_at'].astimezone():%Y-%m-%d}  {r.get('how', 'done'):<8} {r['text'][:110]}", bold=True)
            if r.get("why"):
                typer.echo(f"            {r['why']}")
            if r.get("quote"):
                typer.secho(f"            \"{r['quote'][:150]}\"", fg="bright_black")
            typer.secho(f"            {r['_id']}  from {r.get('title', r.get('source', '?'))[:60]}  closed {by}", fg="bright_black")
        return
    if kind and kind not in openitems.KINDS:
        raise SystemExit(f"--kind is one of: {', '.join(openitems.KINDS)}")
    out = serve.open_items(settings, {"days": days, "limit": serve.OPEN_LIMIT[1], "all": everything, "kinds": [kind] if kind else None}, now)
    total = sum(len(n["items"]) for n in out["notes"])
    tally = {k: sum(n["kinds"].count(k) for n in out["notes"]) for k in openitems.KIND_ORDER}
    typer.secho(f"{total} open item(s) from {len(out['notes'])} session(s) in the last {out['days']} days: "
                + ", ".join(f"{n} {openitems.KIND_NAMES[k]}" for k, n in tally.items() if n), fg="bright_black")
    for n in out["notes"]:
        typer.secho(f"\n{(n['date'] or '')[:10]}  {n['title']}  ({n['folder'] or n['kind']})", bold=True)
        for item_id, text, k in zip(n["ids"], n["items"], n["kinds"]):
            typer.echo(textwrap.fill(text, 100, initial_indent="  - ", subsequent_indent="    "))
            typer.secho(f"    {openitems.KIND_NAMES[k]}  {item_id}", fg="bright_black")


def openitems_model() -> str:
    from . import learn

    return learn.model_name()


@app.command(name="learn")
def learn_cmd(
    since: Annotated[str | None, typer.Option("--since", help="Also take Hermes exchanges stored since then: 36h, 30d, or 2026-10-01.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show which conversations would be read and the estimated cost.")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="At most this many conversations in one run.")] = None,
    idle: Annotated[int, typer.Option("--idle", help="Minutes a conversation must be quiet before it is read.")] = 20,
    profile: Annotated[bool, typer.Option("--profile", help="Rewrite the profile now, then exit.")] = False,
    loop: Annotated[bool, typer.Option("--loop", help="Keep running and re-check on an interval.")] = False,
    interval: Annotated[int, typer.Option("--interval", help="Seconds between checks with --loop.")] = 300,
) -> None:
    """Read quiet Hermes conversations: keep lasting facts, retire replaced ones, write a record."""
    from datetime import datetime, timezone

    from . import learn

    settings = config.load()
    if loop:
        learn.run_loop(settings, interval, idle, typer.echo)
        return
    now = datetime.now(timezone.utc)
    start = sessions_mod.parse_since(since, now) if since else None
    store = learn.Store(settings)
    store.ensure()
    if dry_run:
        new = learn.import_events(store, now, start)
        pending = store.pending()
        states = {r["session_id"]: store.get_state(f"session:{r['session_id']}") for r in pending}
        ready, active, waiting = learn.due(pending, states, now, idle)
        ready = ready[:limit]
        model = learn.model_name()
        tokens, cost = learn.estimate(store, ready, model)
        price = "" if cost is None else f", about ${cost:.2f} on {model}"
        typer.echo(f"dry run: {new} exchange(s) copied in; {len(ready)} quiet conversation(s) to read "
                   f"({sum(r['turns'] for r in ready)} exchanges, about {tokens:,} tokens in{price}); "
                   f"{active} still active, {waiting} waiting after a failed call")
        return
    learner, usage, model = learn.make_learner()
    if profile:
        typer.echo(f"profile: {learn.refresh_profile(store, learner, now, force=True)}")
        return
    counts = learn.run_pass(store, learner, typer.echo, start, idle, limit, now)
    did = learn.refresh_profile(store, learner, now)
    done = ", ".join(f"{n} {what}" for what, n in sorted(counts.items())) or "nothing to read"
    typer.echo(f"learn: {done}; profile {did} ({usage['calls']} model call(s), {usage['input']:,} tokens in, "
               f"{usage['output']:,} out, {model})")
    if counts.get("failed"):
        raise typer.Exit(1)


@app.command(name="stale")
def stale_cmd(
    since: Annotated[str | None, typer.Option("--since", help="Read memories retired since then (36h, 30d, 2026-11-01) instead of since the last run.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show what is stale; keep nothing and write no note.")] = False,
    no_model: Annotated[bool, typer.Option("--no-model", help="Skip the model: only paths, units and old names already kept.")] = False,
    no_fix: Annotated[bool, typer.Option("--no-fix", help="List what is stale; change no memory file.")] = False,
    show_fixes: Annotated[bool, typer.Option("--fixes", help="List the changes made to memory files, newest first.")] = False,
    undo: Annotated[str | None, typer.Option("--undo", help="Put back a file changed by the fix with this id.")] = None,
) -> None:
    """Find memory notes that name what is gone from this machine or was replaced, and list them as open items."""
    from datetime import datetime, timezone

    from . import learn, stale

    settings = config.load()
    if undo:
        path = stale.undo(settings, undo)
        typer.echo(f"put back {path}" if path else f"no fix {undo} (see `recall stale --fixes`)")
        raise typer.Exit(0 if path else 1)
    if show_fixes:
        for f in stale.fixes(settings):
            gone = "  (undone)" if f.get("undone") else ""
            typer.echo(f"{f['id']}  {f['at']:%Y-%m-%d %H:%M}  {Path(f['path']).name}{gone}")
            for e in f["edits"]:
                typer.echo(f"    - {e['old'].strip()[:160]}\n    + {e['new'].strip()[:160]}")
        return
    now = datetime.now(timezone.utc)
    ask = None if no_model else learn.make_learner()[0]
    start = sessions_mod.parse_since(since, now) if since else None
    result = stale.run(settings, ask, now, start, write=not dry_run, do_fix=not no_fix)
    for f in result.fixed:
        typer.echo(f"  {'would fix' if dry_run else 'fixed'} {Path(f['path']).name}" + ("" if dry_run else f" [{f['id']}]"))
        for e in f["edits"]:
            typer.echo(f"    - {e['old'].strip()[:160]}\n    + {e['new'].strip()[:160]}")
    for n in result.new_names:
        typer.echo(f"  old name  {n['old']} -> {n['new']}")
    for f in sorted(result.flags, key=lambda f: (f.title.lower(), f.thing.lower())):
        typer.echo(f"  {f.kind:<5} {f.title.split(': ', 1)[-1]}: {f.thing}" + (f"  ({f.why})" if f.why else ""))
    note = "note written" if result.written else "note unchanged" if not dry_run else "dry run, nothing kept"
    typer.echo(f"stale: {len(result.flags)} stale mention(s), {len(result.new_names)} new old name(s), "
               f"{len(result.fixed)} file(s) {'to fix' if dry_run else 'fixed'}; {note}")


stack_app = typer.Typer(help="What this machine uses now, one value per job (also in the recall app).", no_args_is_help=False)
app.add_typer(stack_app, name="stack")


def _stack_line(it) -> str:
    mark = {"none": "  ", "ok": "ok", "bad": "!!", "waiting": "··", "approval": "??", "stale": "~~"}[it.status()]
    was = f"  (was {', '.join(it.was)})" if it.was else ""
    at = (it.result or {}).get("at")
    stamp = f"  [{at:%Y-%m-%d %H:%M} UTC]" if at and it.status() != "approval" else ""
    return f"  {mark}  {it.job}: {it.value}{was}{stamp}"


@stack_app.callback(invoke_without_command=True)
def stack_list(ctx: typer.Context) -> None:
    """List the stack: ok = the machine agrees, !! = mismatch, ·· = waiting, ?? = needs local approval, ~~ = overdue."""
    if ctx.invoked_subcommand:
        return
    from . import stack

    found = stack.items(config.load())
    for it in found:
        typer.echo(_stack_line(it))
    if not found:
        typer.echo("the stack is empty: add a job with `recall stack set <job> <value>`")


@stack_app.command(name="set")
def stack_set(
    job: Annotated[str, typer.Argument(help="What the value is for, e.g. terminal.")],
    value: Annotated[str, typer.Argument(help="What is used now, e.g. Ghostty.")],
    check: Annotated[str | None, typer.Option("--check", help="Shell command run by `recall doctor` on this machine (\"\" clears it).")] = None,
    expect: Annotated[str | None, typer.Option("--expect", help="Text the check's output must contain.")] = None,
    group: Annotated[str | None, typer.Option("--group", help="Group for the app's cards, e.g. desktop.")] = None,
) -> None:
    """Set what is used now for a job. The value it replaces is kept in its history."""
    from . import stack

    try:
        it = stack.set_value(config.load(), job, value, "cli", check=check, expect=expect, group=group)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(_stack_line(it))
    if check:
        typer.echo("Review the command on this machine with recall stack approve <job>.")


@stack_app.command(name="conflicts")
def stack_conflicts(
    review: Annotated[bool, typer.Option("--review", help="Choose what to do with each memory.")] = False,
    dismissed: Annotated[bool, typer.Option("--dismissed", help="Show dismissed conflicts instead.")] = False,
) -> None:
    """List possible conflicts with the current stack. Read-only unless --review is given."""
    from . import stale

    settings = config.load()
    rows = [c for c in stale.conflicts(settings) if c["dismissed"] == dismissed]
    typer.echo(f"{len(rows)} {'dismissed' if dismissed else 'open'} conflict(s)")
    handled = set()
    for row in rows:
        if row["source"] in handled:
            continue
        typer.echo(f"\n{row['source']}  {row['change']!r}\n  {row['text']!r}")
        if not review:
            continue
        choices = ["reopen"] if dismissed else ["correct", "historical", "dismiss"]
        action = typer.prompt(" / ".join([*choices, "skip"]), default="skip").strip().lower()
        if action not in choices:
            continue
        if action == "historical" and not typer.confirm("Move this memory to Retired and out of active search?"):
            continue
        fact = typer.prompt("Corrected memory") if action == "correct" else None
        try:
            stale.resolve_conflict(settings, row["id"], action, fact)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        if action in ("correct", "historical"):
            handled.add(row["source"])
        typer.echo("Saved.")


@stack_app.command(name="restore")
def stack_restore(job: str) -> None:
    """Restore the previous distinct value in recall, leaving machine settings alone."""
    from . import stack

    settings = config.load()
    item = stack.get(settings, stack.slug(job))
    if not item or not item.was:
        typer.echo("This job has no previous value.", err=True)
        raise typer.Exit(1)
    try:
        restored = stack.set_value(settings, item.job, item.was[0], "cli", revision=item.revision)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(_stack_line(restored))


@stack_app.command(name="approve")
def stack_approve(job: str) -> None:
    """Review and allow this job's exact shell command on this machine."""
    from . import current, stack

    item = stack.get(config.load(), stack.slug(job))
    if not item or not item.check:
        typer.echo("No check for that job.", err=True)
        raise typer.Exit(1)
    # Escape control characters, including terminal escapes and bidi overrides.
    typer.echo(f"Job: {ascii(item.job)}\nCommand: {ascii(item.check)}")
    typer.confirm("Run this command periodically and share its output with recall?", abort=True)
    current.approve(item.slot())
    typer.echo("Approved locally. The next doctor pass will check it.")


@stack_app.command(name="remove")
def stack_remove(job: Annotated[str, typer.Argument(help="The job to take off the stack.")]) -> None:
    """Take a job off the stack. Its values still count as old names for `recall stale`."""
    from . import stack

    ok = stack.remove(config.load(), stack.slug(job), "cli")
    typer.echo(f"removed {job}" if ok else f"no job {job!r} on the stack")
    raise typer.Exit(0 if ok else 1)


@app.command(name="learned")
def learned_cmd(
    retired: Annotated[bool, typer.Option("--retired", help="List memories that a newer fact replaced.")] = False,
    restore: Annotated[str | None, typer.Option("--restore", help="Bring a retired memory back: memory:xxxxxxxxxxxx.")] = None,
    show_profile: Annotated[bool, typer.Option("--profile", help="Print the profile Hermes is given.")] = False,
    limit: Annotated[int, typer.Option("--limit", help="How many to list.")] = 20,
) -> None:
    """What recall learned from Hermes and Claude Code conversations, and what it retired."""
    from . import learn
    from .agent import memory

    settings = config.load()
    if restore:
        n = memory.restore(settings, restore)
        typer.echo(f"restored {restore}" if n else f"nothing retired under {restore}")
        return
    if show_profile:
        doc = learn.profile(settings)
        typer.echo(f"{doc['text']}\n\n(written {doc['written'].astimezone():%Y-%m-%d %H:%M} from {doc.get('sources', '?')} "
                   f"notes and memories)" if doc else "no profile yet; `recall learn --profile` writes one")
        return
    if retired:
        rows = memory.retired(settings, limit)
        for r in rows:
            mark = r["retired"]
            by = f" by {mark['by']}" if mark.get("by") else ""
            typer.echo(f"{r['source']}  retired {mark['at'].astimezone():%Y-%m-%d}{by} ({mark['why']})\n    {r['text']}")
        typer.echo(f"{len(rows)} retired; bring one back with `recall learned --restore <id>`" if rows else "nothing retired")
        return
    rows = [r for r in memory.recent(settings, 500) if "learned" in r["tags"]][:limit]
    for r in rows:
        typer.echo(f"{r['source']}  {r['created_at'].astimezone():%Y-%m-%d}  {r['text']}")
    typer.echo(f"{len(rows)} learned fact(s); remove a wrong one with the `forget` tool or `recall rm <id>`" if rows
               else "nothing learned yet")


@app.command(name="catch-up")
def catch_up_cmd(
    days: Annotated[int, typer.Option("--days", "-d", help="How far back to look.")] = 7,
    no_profile: Annotated[bool, typer.Option("--no-profile", help="Leave out the profile.")] = False,
) -> None:
    """The profile, then every Claude Code and Hermes session of the last few days with what it left open."""
    from . import serve

    typer.echo(serve.catch_up(config.load(), days, with_profile=not no_profile))


@app.command(name="doctor")
def doctor_cmd(
    alert: Annotated[bool, typer.Option("--alert", help="Send a failure to the phone (Bark) the second time it is seen.")] = False,
    loop: Annotated[bool, typer.Option("--loop", help="Keep running and re-check on an interval.")] = False,
    interval: Annotated[int, typer.Option("--interval", help="Seconds between checks with --loop.")] = 600,
    test_alert: Annotated[bool, typer.Option("--test-alert", help="Send one test message the way a real alert would go, then exit.")] = False,
) -> None:
    """Check every part of recall: services, database, search, embeddings, vault key."""
    if test_alert:
        how = doctor_mod.push("recall: test alert", "This is what a recall problem will look like. Nothing is wrong.")
        typer.echo(f"test alert sent by: {how}")
        raise typer.Exit(0 if how in ("pushover", "bark") else 1)
    settings = config.load()
    if loop:
        doctor_mod.run_loop(settings, interval, alert, typer.echo)
        return
    checks = doctor_mod.once(settings, alert, typer.echo)
    for line in doctor_mod.report(checks):
        typer.echo(line)
    failed = sum(c.failed for c in checks)
    typer.echo("all good" if not failed else f"{failed} problem{'s' if failed > 1 else ''}")
    if failed:
        raise typer.Exit(1)


@app.command(name="serve")
def serve_cmd(
    socket: Annotated[Path | None, typer.Option("--socket", help="Socket path (default $XDG_RUNTIME_DIR/recall.sock).")] = None,
) -> None:
    """Answer context requests on a local socket (for Hermes's memory provider)."""
    from . import serve

    serve.run(config.load(), socket, typer.echo)


@app.command(name="mcp")
def mcp_cmd() -> None:
    """Run recall as an MCP server on stdio (clients start this themselves)."""
    from .mcp_server import main as serve

    serve()


@app.command(name="mcp-online")
def mcp_online_cmd() -> None:
    """Run recall as an online MCP server (HTTP on a local port, behind a sign-in)."""
    from .online import main as serve

    serve()


@app.command()
def rm(source: Annotated[str, typer.Argument(help="Exact source id from `recall list`.")]) -> None:
    """Remove a source and all its chunks."""
    settings = config.load()
    n = ingest.remove(settings, source)
    typer.echo(f"removed {n} chunk(s)")


@app.command(name="condense")
def condense_cmd(
    source: Annotated[str | None, typer.Argument(help="The note to shorten: its id from `recall list` or `--list`.")] = None,
    show_list: Annotated[bool, typer.Option("--list", help="List the notes past the size limit, and the originals kept.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show the note's size and the estimated cost; change nothing.")] = False,
    restore: Annotated[bool, typer.Option("--restore", help="Put the note's original back.")] = False,
    max_kb: Annotated[int | None, typer.Option("--max-kb", help="Size limit in KB (default RECALL_NOTE_MAX_KB, else 40).")] = None,
) -> None:
    """Shorten one note that grew too long, with the model. The original is kept; --restore brings it back."""
    from . import condense, learn

    settings = config.load()
    limit = condense.max_kb() if max_kb is None else max_kb
    if show_list or not source:
        big = condense.oversized(settings, limit) if limit else []
        typer.echo(f"{len(big)} note(s) past {limit} KB" + (":" if big else "") if limit else "the size limit is off (RECALL_NOTE_MAX_KB=0)")
        for s in big:
            typer.echo(f"  {s.kb:>4} KB  {s.title}")
            typer.secho(f"           {s.source}", fg="bright_black")
        rows = condense.kept(settings)
        if rows:
            typer.echo(f"{len(rows)} original(s) kept (`recall condense --restore <id>` puts one back):")
            for r in rows:
                when = f"{r['at'].astimezone():%Y-%m-%d}" if r.get("at") else "?"
                typer.echo(f"  {when}  {round((r.get('chars') or 0) / 1000):>4} KB  {r['title']}")
                typer.secho(f"                  {r['_id']}", fg="bright_black")
        return
    if restore:
        n = condense.restore(settings, source)
        typer.echo(f"restored the original of {source} ({n} chunk(s))" if n else f"no original kept for {source}")
        return
    model = learn.model_name()
    if dry_run:
        docs = list(db.chunks(settings).find({"source": source}, {"text": 1, "chunk_index": 1, "tags": 1}))
        if not docs:
            raise SystemExit(f"nothing stored under {source}")
        text = condense.text_of(docs)
        tokens = (len(text) + len(condense.SYSTEM)) // 4
        price = learn.PRICES.get(model)
        target = condense.target_chars(len(text), limit)
        cost = "" if price is None else f", about ${(tokens * price[0] + target / 4 * price[1]) / 1e6:.2f} on {model}"
        note = "" if condense.is_note(source, docs[0].get("tags")) else " (not a note: it would be refused)"
        typer.echo(f"dry run: {source} is {len(text):,} characters in {len(docs)} chunk(s){note}; "
                   f"it would be condensed to about {target:,} (about {tokens:,} tokens in{cost})")
        return
    ask, usage, model = learn.make_learner()
    try:
        done = condense.condense(settings, source, ask, model, limit)
    except (LookupError, ValueError, learn.Declined) as exc:
        raise SystemExit(str(exc)) from None
    typer.echo(f"condensed {source}: {done.before:,} -> {done.after:,} characters, {done.chunks} chunk(s) "
               f"({usage['input']:,} tokens in, {usage['output']:,} out, {model}); "
               f"`recall condense --restore {source}` brings the original back")


@app.command()
def remember(
    fact: Annotated[str, typer.Argument(help="One standalone sentence.")],
    tag: Annotated[list[str] | None, typer.Option("--tag", "-t", help="Topic tag; repeat for more.")] = None,
    replaces: Annotated[str | None, typer.Option("--replaces", help="A memory this fact corrects: memory:xxxxxxxxxxxx.")] = None,
) -> None:
    """Store one durable fact; with --replaces, retire the memory it corrects."""
    from .agent import memory

    try:
        source = memory.remember(config.load(), fact, tag, replaces=replaces)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    typer.echo(f"stored as {source}" + (f"; retired {replaces} (`recall learned --restore {replaces}` brings it back)"
                                         if replaces else ""))


@app.command(name="rooms")
def rooms_cmd(
    create: Annotated[str | None, typer.Option("--create", help="Make a room with this name.")] = None,
    purpose: Annotated[str | None, typer.Option("--purpose", help="What the new room is for.")] = None,
    invite: Annotated[str | None, typer.Option("--invite", help="Make a code another account joins this room with.")] = None,
    join: Annotated[str | None, typer.Option("--join", help="Join another account's room with its invite code.")] = None,
    as_name: Annotated[str | None, typer.Option("--as", help="With --join: the name to know the room by here.")] = None,
    leave: Annotated[str | None, typer.Option("--leave", help="Leave a room another account shared.")] = None,
    members: Annotated[str | None, typer.Option("--members", help="Who else uses this room.")] = None,
    remove_member: Annotated[str | None, typer.Option("--remove-member", help="With --room: take this account (user id, or owner) out.")] = None,
    room: Annotated[str | None, typer.Option("--room", help="The room --remove-member works on.")] = None,
) -> None:
    """Rooms: pools of memories apart from your own, which assistants (and other accounts) share by naming them."""
    from . import rooms

    settings = config.load()
    try:
        if create:
            made = rooms.create(settings, create, purpose, by="cli")
            typer.echo(f"room '{create}' created" if made else f"room '{create}' already exists")
        elif invite:
            code, expires = rooms.invite(settings, settings, invite, by="cli")
            typer.echo(f"{code}\nworks once, until {expires:%Y-%m-%d %H:%M} UTC: the other account joins with "
                       f"join_room or `recall rooms --join <code>`")
        elif join:
            typer.echo(f"joined; the room is '{rooms.join(settings, settings, join, as_name)}' here")
        elif leave:
            typer.echo(f"left room '{leave}'" if rooms.leave(settings, leave) else f"'{leave}' is not a room shared with you")
        elif members:
            found = rooms.members(settings, settings, members)
            for m in found:
                typer.echo(f"{m['who']}" + (f"  joined {m['joined_at']:%Y-%m-%d}" if m.get("joined_at") else ""))
            typer.echo(f"{len(found)} other account(s)")
        elif remove_member:
            if not room:
                raise SystemExit("--remove-member needs --room")
            done = rooms.remove_member(settings, settings, room, remove_member)
            typer.echo(f"removed {remove_member} from '{room}'" if done else f"{remove_member} is not in '{room}'")
        else:
            found = rooms.listing(settings)
            for r in found:
                extra = " (shared with you)" if r.get("shared") else (f" (+{r['members']} accounts)" if r.get("members") else "")
                typer.echo(f"{r['name']:<16} {r['memories']:>5} memories{extra}  {r.get('purpose') or ''}".rstrip())
            typer.echo(f"{len(found)} room(s)" if found else "no rooms yet; `recall rooms --create claude` makes one")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


@app.command(name="accounts")
def accounts_cmd(
    add: Annotated[str | None, typer.Option("--add", help="Give this user id (the sign-in's `sub`) a recall of its own.")] = None,
    note: Annotated[str | None, typer.Option("--note", help="Who the new account is, for your own list.")] = None,
    remove: Annotated[str | None, typer.Option("--remove", help="Take this user id out and delete everything in its recall.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm --remove.")] = False,
) -> None:
    """Accounts: other sign-ins, each with a recall of its own (its own database, memory tools only)."""
    from . import accounts

    settings = config.load()
    if add and remove:
        raise SystemExit("--add or --remove, not both")
    if add:
        try:
            account, report = accounts.add(settings, add, note)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        typer.echo(report)
        typer.echo(f"{account.subject} can sign in now; their recall is the database {account.database}")
        return
    if remove:
        if not yes:
            raise SystemExit(f"this deletes everything in {remove}'s recall; run again with --yes")
        try:
            gone = accounts.remove(settings, remove)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        typer.echo(f"removed {gone.subject} and dropped {gone.database}" if gone else f"no account {remove}")
        return
    found = accounts.listing(settings)
    for a in found:
        when = a.get("created_at")
        typer.echo(f"{a['subject']:<36} {a['database']}  {when:%Y-%m-%d}  {a.get('note') or ''}".rstrip()
                   if when else f"{a['subject']:<36} {a['database']}  {a.get('note') or ''}".rstrip())
    typer.echo(f"{len(found)} account(s)" if found else
               "no accounts yet; `recall accounts --add <user id>` adds one (the server logs the id of a sign-in it refuses)")


def main() -> None:
    try:
        app()
    except RateLimitError as exc:
        raise SystemExit(f"voyage rate limit: {str(exc).splitlines()[0]}")


if __name__ == "__main__":
    main()
