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

## Privacy and integrations

Atlas stores indexed content. Voyage AI processes text for embeddings. Start with non-sensitive examples and review what each integration can read before enabling it. Connected assistants may retrieve indexed material.

Optional features include session summaries, open-item tracking, an MCP server, metrics and event ingestion. Use `uv run recall <command> --help` for individual commands. Changing the embedding model or dimensions requires re-embedding existing material.

## Development

Run the Python tests with `uv run pytest -q`. With Node.js installed, run the web tests with `node --test deploy/cloudflare/test/*.js`.

## License

[MIT](LICENSE)
