# recall

Save a note, file, PDF or URL and find it later using your own words. recall combines full-text and vector search so you can look up an exact error message or ask about a decision you only partly remember.

[Project overview](https://bayar.dev/projects#recall) · [CLI source](src/recall/cli.py) · [Configuration](.env.example)

## Quickstart

You'll need Python 3.12+, [uv](https://docs.astral.sh/uv/), a MongoDB Atlas deployment with full-text and vector search, and a Voyage AI key.

```sh
git clone https://github.com/namchinbayar/recall.git
cd recall
uv sync
cp .env.example .env
```

Set `MONGODB_URI` and `VOYAGE_API_KEY` in your local `.env`. Use a dedicated database and restrict access to trusted clients. Give the application only the permissions needed for that database and ensure the account running initialization can create search indexes. Keep credentials out of Git.

```sh
uv run recall init
```

Wait for the search indexes to become active in Atlas. Then try a round trip with a sample note.

```sh
echo "We chose SQLite for the prototype so it can run offline." | uv run recall add - --title "Prototype decision"
uv run recall search "Why did we pick an embedded database?"
```

Look for the prototype note in the results. If it hasn't appeared yet, check the index status and allow time for the new document to be indexed.

## Everyday use

```sh
uv run recall add ./notes.md --tag design
uv run recall search "keyboard shortcuts" --tag design --full
uv run recall list
uv run recall --help
```

Replace `./notes.md` with a file you want to index. Re-adding a file replaces its stored content. For ongoing folder sync, review the [sample configuration](contrib/sync.example.toml) and preview changes with `uv run recall sync --dry-run`.

### Categories

Every memory can carry one category from a fixed list, next to its freeform tags: identity, preferences, stack, projects, people, devices, health, money, places, routines. An assistant picks it when it calls `remember`, and `recall learn` picks one for each fact it keeps. Memories stored without one are sorted in batches by a model:

```sh
uv run recall categories                      # how many memories each category holds
uv run recall categories stack                # the memories in one
uv run recall categories --backfill --dry-run # how many have none, and how many model calls sorting takes
uv run recall categories --backfill           # sort them (needs ANTHROPIC_API_KEY)
uv run recall categories --set memory:0123456789ab devices
```

Assistants browse with `list_categories`, `list_memories(category=)` and `search(category=)`. The web app's Memories page has a row of categories, and each memory's category can be changed there.

### Freshness

A memory is true on the day it is stored, and nothing says so again unless someone does. Each memory keeps when it was last confirmed (`verified_at`): saving the same fact again confirms it, and so does `confirm_memory`, the web app's Still true button, or `recall stale --confirm`. A memory nobody confirmed for longer than its category allows is labeled stale in `search` and `list_memories`, so an assistant checks it before relying on it. Nothing is hidden or removed.

Tools, devices and routines go stale after 180 days, projects after 120, everything else after a year, and identity never. `RECALL_STALE_DAYS` sets one number for all of them; 0 turns the labels off.

```sh
uv run recall stale                               # the stale memories, longest unconfirmed first
uv run recall stale --confirm memory:0123456789ab # this one still holds
```

Assistants list them with `list_memories(stale=true)`; the web app's Memories page has a Stale view.

### Device card

`recall device` reads what a machine is off the machine itself: system, kernel, desktop, processor, memory, graphics, disks, the versions of named packages and the user services that run. It stores that as one source, `device:<hostname>`, in place of the last card, and only when something changed. A hand-written note about a computer can then no longer be the newest word on it.

```sh
uv run recall device --dry-run   # print the card, store nothing
uv run recall device             # store it
```

`contrib/systemd/recall-device.service` runs it once a day. `RECALL_DEVICE_PACKAGES=niri,ghostty,...` names the packages to list in place of the default ones.

### Profile sections

The profile `recall learn` keeps has five parts: identity, preferences, stack, projects and focus (what happened lately). Whoever asks can take only what it needs:

- The `profile` tool takes `sections`, `project` (Projects and Lately narrowed to that project) and `compact` (who you are and how to work with you, about 100 words).
- `recall serve` takes the same three on `{"op": "profile"}`, and the Claude Code hook sends the folder's project name by itself.
- `GET /api/v1/profile?sections=stack,projects&project=name&compact=1` returns the text and every section.
- A client with no hook gets the compact profile with its first `search`, once per half hour. Set `RECALL_PROFILE_WITH_SEARCH=0` to turn that off.

## Privacy and integrations

Atlas stores indexed content. Voyage AI processes text for embeddings. Start with non-sensitive examples and review what each integration can read before enabling it. Connected assistants may retrieve indexed material.

Optional features include session summaries, open-item tracking, an MCP server, metrics and event ingestion. Use `uv run recall <command> --help` for individual commands. Changing the embedding model or dimensions requires re-embedding existing material.

## Development

Run the Python tests with `uv run pytest -q`. With Node.js installed, run the web tests with `node --test deploy/cloudflare/test/*.js`.

## License

[MIT](LICENSE)
