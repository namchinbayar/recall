# recall

Personal knowledge base on MongoDB Atlas. Feed it URLs, files, and notes;
search them by meaning. Step one of a three part build: knowledge base,
then metrics, then an agent with memory of both.

## Setup

### 1. Atlas cluster

1. Sign in at https://cloud.mongodb.com and create a project.
2. Build a cluster. Pick **M10** (smallest dedicated tier) so the startup
   credits get used; M0 works for a trial but is throttled and shared.
3. Under **Database Access** create a user with read/write on any database.
4. Under **Network Access** add your current IP (or 0.0.0.0/0 while testing).
5. **Connect -> Drivers** and copy the `mongodb+srv://` connection string.

### 2. Voyage AI key (embeddings)

Create it inside Atlas: project sidebar -> **AI Model APIs** -> **Model API
Keys** -> Create. Leave Cloud Provider and Geography on **Any (Agnostic)**.
Such keys bill through the Atlas project (and its credits), carry no
payment-method throttle, and work on the client's default endpoint with
every Voyage model. A US- or EU-scoped key only serves a subset of models
and needs `VOYAGE_BASE_URL` pointed at its regional host.

Keys from the standalone dashboard.voyageai.com also work, but without a
payment method they are limited to 3 requests and 10K tokens per minute.

### 3. Local

```bash
cp .env.example .env     # then fill in MONGODB_URI and VOYAGE_API_KEY
uv sync
uv run recall init       # creates the vector search index
```

The index builds asynchronously. `recall search` returns nothing until the
Atlas UI shows the index as Active, usually under a minute.

## Use

```bash
uv run recall add https://example.com/some-article --tag reading
uv run recall add ~/notes/niri.md --tag desktop --tag config
cat snippet.txt | uv run recall add - --title "that snippet"
uv run recall add paper.pdf
uv run recall add https://example.com/paper.pdf   # a PDF at a URL is read as a PDF
# A page that only fills in once its scripts run reads as nothing this way. With
# CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_BROWSER_TOKEN set, such a page is loaded
# again in a browser (Cloudflare Browser Run) and that text is saved.

uv run recall search "how does the compositor reload its config"
uv run recall search "sleep tracking" --tag health -n 10 --full
uv run recall search "niri crash last week"          # time words become a date window
uv run recall search "what did I work on yesterday"  # only a time: that day's sessions, newest first
uv run recall search "descope" --since 2026-11-01 --until 2026-11-15

uv run recall catch-up --days 7    # the profile, then each recent session and what it left open
uv run recall list
uv run recall rm file:/home/you/notes/niri.md
```

Search returns the best chunk of each source, so one long note cannot fill
the page. Time words in a query ("yesterday", "last week", "3 days ago", "past 3
days", "over the weekend", "in October", "last year", "since 2026-11-20", "on
Monday") are read in `RECALL_TZ` (default:
the machine's zone) and filter both retrievers by `created_at`; the rest of
the query is ranked as usual. The search indexes need `created_at` as a
field; `recall init` adds it to older ones (they keep answering while they
rebuild).

Install it on your PATH with `uv tool install --editable .` and drop the
`uv run` prefix. Outside the project folder, `recall` looks for its env file
at `$RECALL_ENV`, then `./.env`, then `~/.config/recall/env`, then the
project's own `.env`, so copy `.env` to `~/.config/recall/env` once.

## Folder sync

`recall add` saves a file once; when the file changes, recall keeps answering
from the old copy. `recall sync` keeps the files and folders listed in
`~/.config/recall/sync.toml` current: it saves what is new or changed and
removes what is gone. Each chunk carries its file's hash, so a pass only
touches what changed.

```bash
cp contrib/sync.example.toml ~/.config/recall/sync.toml   # then edit the paths
recall sync --dry-run      # what would be saved, removed, skipped, and why
recall sync                # do it once
```

```toml
[[watch]]
path = "~/.claude/projects/-home-you/memory"   # a folder or one file
title = "Claude memory"       # folder: label before each file name
tags = ["claude", "memory-note"]
include = ["*.md"]            # default *.md and *.txt
exclude = ["MEMORY.md", "drafts/"]
```

Everything in recall can be read by the models that search it, so sync refuses
some files whatever the config says: key and env files, binary files, and any
file whose text looks like it holds a secret (an API key, a private key, a
password in a URL, an SSN or EIN). They show up as `skip` lines with the kind
of secret and the line number, never the value. Inside a watched folder,
hidden files and folders and symlinks are skipped too; give a dotfile its own
`[[watch]]` entry to save it. A copy saved before a secret appeared in the
file is removed.

A file saved earlier with `recall add` keeps its title and tags unless the
watch sets its own. A source sync did not save is never removed by it. When a
watch path is missing (an unmounted disk), nothing is removed. When a
`[[watch]]` entry leaves the config, its files stay until `recall sync --prune`.

To keep it running, install the service. It checks file names, sizes and
change times every minute and only opens files and the database when one
moved; once an hour it compares with the database anyway.

```bash
cp -r contrib/systemd/recall-sync.service{,.d} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recall-sync.service
journalctl --user -u recall-sync -f     # one line per pass that changed something
```

## Session notes

A Claude Code session leaves a transcript on disk and nothing else: what was
decided, and why, is hard to find a week later. `recall sessions` reads
transcripts that have been quiet for 30 minutes, asks Claude for a short
record, and stores it as `session:<id>` with the tag `session-note`:

```
Session: Search reranker tuned, sync loop fixed (2026-11-09)
## Done        what was built, changed, fixed or found out
## Decisions   each one with its reason
## Still open  unfinished, deferred, waiting on someone
## Where       paths, services, commands, commit ids, dates
```

```bash
recall sessions --dry-run              # what is due, and the estimated cost
recall sessions                        # summarize sessions that went quiet since the first run
recall sessions --since 30d --dry-run  # reach back: count and cost first
recall sessions --since 30d            # then do it
recall search "why did we change the reranker" --tag session-note
```

- It reads the `projects` folder of `~/.claude` and of every other folder in the home
  directory whose name starts with `.claude` (a second account, a second desktop app), so
  a new one is picked up without a setting. `RECALL_SESSION_ROOTS`, colon-separated, names
  the folders instead. Sub-agent transcripts are left out.
- Only what was said goes to the model: your messages, the assistant's replies,
  and one line per command run or file edited. Tool output, images and
  reasoning are left out, and a message over 6,000 characters keeps its start
  and end.
- "Quiet for 30 minutes" is the trigger, not the session ending: a desktop
  session can stay open for days. When a summarized session continues, only
  the new part is read and the note is rewritten from the old note plus the
  new part.
- Sessions with nothing worth finding later get no note. A note that looks
  like it contains a secret is not stored (`secret` in the output).
- The model is `RECALL_SUMMARY_MODEL`, else `RECALL_MODEL`, else
  `claude-opus-5-5`, at effort `RECALL_SUMMARY_EFFORT` (default `low`). A
  session costs about two to eight cents on Opus 5.5 (three test sessions:
  34K tokens in, 2.8K out, $0.19); Sonnet 5.5 is half that and Haiku 5.5
  about a fortieth. `--dry-run` gives the estimate for what is due.
- State (how far each transcript was read, and its note) is
  `~/.local/state/recall/sessions.json`. Only sessions that change after the
  first run are picked up, so installing the service never starts a backfill
  by itself.

```bash
cp -r contrib/systemd/recall-sessions.service{,.d} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recall-sessions.service
```

## Open items

Every session note ends with a "Still open" list, and `recall catch-up`, the `open_items`
request and anything built on them show those lists. A note is a record of its day and is
never rewritten, so an item stayed on its list after a later session did it.

`recall-sessions.service` now settles them. After each pass it shows every new session note
(Claude Code and Hermes) to the model next to the items earlier sessions left open, and asks
which of them this session settled:

- **done**: the note shows the thing was done.
- **dropped**: it was decided against, or what it concerns was removed or replaced.
- **carried**: the note lists the same thing again as still open, so the older copy goes and
  the newer one stands.

Each open item also gets a **kind**, from one more small call per note, because a day of
sessions leaves about sixty items and only some of them need you:

| Kind | Shown as | What it is |
|---|---|---|
| `step` | yours | only you can do it: a tap, a sign-in, a choice, an answer |
| `todo` | unfinished | work an assistant could pick up: not built, not fixed, not committed |
| `waiting` | waiting | on someone else or on a date: a refund, a reply, a result |
| `check` | unverified | something not tested or not confirmed, with no action attached |
| `idea` | idea | an option nobody decided on |

Lists put your steps first. Where assistants read the list (`catch-up`, the `open_items`
request and tool), unverified caveats and ideas drop out after a week; the app's Open page
and `recall open --all` keep showing them. An item keeps its kind for as long as its note
lists it.

An item's id comes from its note and its words, so a note that is rewritten (its session went
on, or the notes were rewritten in bulk) gives a reworded item a new id. A closure stays with
the item anyway: before each settling pass, a closure whose item its note no longer lists goes
to the open item of the same note that reads most like it, when the two share at least 60% of
their words (in order or not). Nothing is asked of a model. The old closure stays, marked as
carried, so `recall open --reopen` on the new id keeps the item open.

```bash
recall open                        # what is open now, by session, each item with its kind and id
recall open --kind step            # only what needs you (step, todo, waiting, check or idea)
recall open --all                  # also the unverified caveats and ideas older than a week
recall open --closed               # the latest closures: how, why, the words quoted, the session that did it
recall open --done open:1a2b3c4d5e6f --why "did it by hand"
recall open --reopen open:1a2b3c4d5e6f
recall open --settle --since 14d --dry-run   # how many notes would be asked about and sorted, and the cost
recall open --settle --since 14d             # settle and sort once; the service only looks at the last 3 days
```

What the model may decide, and what code decides:

- The model sees one note and at most 40 open items: those of earlier notes (up to 60 days
  older) from the same folder, and those of notes close to it in meaning.
- Code accepts a closure only for an item that was shown, with a reason, and with words
  quoted from the note that are really in the note. A second call then looks at each proposed
  closure alone and must agree; "work on the same subject" and "partly done" are a no.
- At most eight closures per note. A note is looked at once, and again if its session
  continues and the note is rewritten.
- The notes are never changed, so a search still finds what was open on that day. Closures
  live apart in the `open_items` collection; `--reopen` deletes one and the item is back.

Most of what stays on the list is a step only you can take ("sign in on the phone") or a
caveat no session comes back to, and no later note will ever settle those. You close them
where you are: `recall open --done <id>`, the Done button on the app's Open page, or by
telling any assistant that has recall ("I did that"): it finds the item with the
`open_items` tool and closes it with `close_open_item`. A closure made this way records
where it was said (by hand, in the app, through an assistant).

An item is open while its note still lists it and no closure exists for it. That only takes
off what a later note shows was settled. On the first run over 14 days of notes (97 notes,
294 items) it closed 31 items, 21 of them from that window; most of what stayed is a step
only the owner can take or a caveat no session came back to, and those leave the list with
`--done` or when they age out of the window. One note costs
about 6,000 tokens in (a cent or two on Sonnet 5.5, less on Haiku), with the same model
setting as `recall learn` (`RECALL_LEARN_MODEL`, else `RECALL_SUMMARY_MODEL`).

## Health check

`recall doctor` checks every part and prints one line each: the services are
running and not restarting in a loop, Atlas answers, both search indexes are
ready, the plain indexes exist (a warning when one is missing), metrics are arriving, Voyage answers, no Hermes events are stuck in the
spool, the vault key is present and private, and the Claude API key works.
With `RECALL_ONLINE_HEALTHZ=https://name.example/healthz` set, it also checks
that the hosted recall (see "Online") is up and can reach its database.
It exits 1 when something failed.

```bash
recall doctor
recall doctor --test-alert     # one test message to the phone
```

`recall-doctor.service` runs it every ten minutes with `--alert`. A failure
seen on two checks in a row is sent to the phone through Bark (`BARK_KEY`;
encrypted when `BARK_ENC_KEY` holds the 32-character key set in the Bark app),
or as a desktop notification without the key. A new problem is sent as a
critical alert, which rings even when the phone is silenced. One more message says when everything is fine again, and a
reminder goes out once a day while something stays broken. Warnings (no
events for 36 hours, the Claude API unreachable) are shown but never sent.
It cannot notice the machine being off, or Proton Pass being unreachable, since
the doctor cannot start then either.

```bash
cp -r contrib/systemd/recall-doctor.service{,.d} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recall-doctor.service
```

### Notes that grew too long

A note kept by assistants only grows: each session adds what it did and little is taken
out, so a Claude Code memory file can reach 78 KB of current facts mixed with superseded
steps, and search answers from the stale parts as readily as from the current ones.
`recall doctor` warns (never alerts) about every note past `RECALL_NOTE_MAX_KB` (default 40;
0 turns the warning off). A note here is a synced file tagged `memory-note`, a saved note
(`note:...`) or a session note (`session:...`); saved pages, files added by hand and synced
configs are never flagged or condensed.

```bash
recall condense --list                       # the notes past the limit, and the originals kept
recall condense <source> --dry-run           # its size and the estimated cost
recall condense <source>                     # shorten it with the model
recall condense --restore <source>           # put the original back
```

`recall condense` asks the model (the `recall learn` setting: `RECALL_LEARN_MODEL`, else
`RECALL_SUMMARY_MODEL`, else `RECALL_MODEL`) to keep every lasting fact, decision and current
state and to drop history and repeats, aiming for a third of the note and at most half the
limit. An answer that is hardly shorter, empty, or looks like it holds a secret is refused and
nothing changes. The original moves whole to the `originals` collection, where no search
looks; condensing the same note again keeps the first original. A synced file keeps its sync
hash, so `recall sync` leaves the condensed text alone until the file itself changes; then the
whole file is saved again and the doctor warns again. The file on disk is never touched.

## Search quality

`recall eval` answers "did that change make search better or worse?". It reads a question
set, puts each question through the same search the assistants use, and reports how often
the answer came first, how often it was among the results, and which questions missed.

```bash
cp contrib/eval.example.toml ~/.config/recall/eval.toml   # then write your own questions
recall eval                 # the numbers, and every question that went wrong
recall eval --save          # keep this run as the baseline
recall eval --no-rerank     # the same questions with one thing changed, against the baseline
recall eval -v              # every question with its place and top score
```

```toml
[[case]]
q = "where do the services read their secrets from"
expect = "file:~/notes/secrets-proton-pass.md"     # or a list: any of them counts
avoid = "file:~/notes/secrets-1password.md"        # a replaced note that must not come first

[[case]]
q = "best sourdough hydration ratio"
expect = []                                        # nothing stored answers it: stay quiet
```

- `expect` and `avoid` are source ids as `recall list` prints them; `*` matches any run of
  characters and `file:~/` is the home folder.
- A question with an empty `expect` passes when the top score stays under 0.55, the mark
  below which the Hermes provider hands nothing over.
- A question whose expected source is no longer stored is listed apart and not counted:
  search cannot find what is not there.
- With a baseline saved (`~/.local/state/recall/eval.json`), every later run ends with what
  moved: which questions got better and which got worse.
- A source that quotes the questions themselves (the note of a session spent on the
  question set, a README that uses one as its example) matches them word for word. Put
  `ignore = ["session:0b1f6c1e-*"]` above the cases and such sources are left out of
  every result before it is judged.
- A case can carry `group = "sessions"` (any label of your own). The report then counts
  each group apart, which shows where search is weak: plain notes, a decision inside a
  session note, a fact deep in a long note, a time in the question, exact words.
- Each question costs one embedding call and one rerank call. Nothing is written to the
  database.
- Feedback (below) changes rankings, so check it the same way: `recall eval --save` with
  `RECALL_FEEDBACK_WEIGHT=0`, then `recall eval` with the default, and keep the weight only
  if no question got worse.

### Feedback

Assistants can say a search hit helped or misled with the `feedback` tool (the app has
Helped and Misled buttons under each search result; the API takes `POST /api/v1/feedback`).
Every judgement is kept in the `feedback` collection with the query, who gave it and why.
`source_scores` keeps one value per source between -1 and 1, moved by each judgement with a
Rescorla-Wagner step (`v += 0.2 * (r - v)`, r = +1 or -1), so one vote is never decisive.
Old judgements fade: the value halves every `RECALL_FEEDBACK_HALF_LIFE_DAYS` (default 90)
without new ones. Search adds `RECALL_FEEDBACK_WEIGHT` (default 0.05, the recency bonus's
scale) times the value to a hit's score, so feedback breaks near-ties and pushes down
sources that keep misleading; relevance still decides. 0 turns it off. A source marked
misleading at least three times, still below -0.6, shows in `recall doctor` as a warning;
nothing is retired or removed for it. Search results over MCP end with a one-line reminder
that the tool exists. `recall init` creates the index `source_scores` is read by.

Write the questions from the sources, the way they would really be asked, and not from what
search returns today; otherwise the set only measures what already works. The question set
is personal, so it stays outside the repository.

## Hermes memory provider

Hermes can use recall as its external memory, so that what it knows comes from
the same store every other assistant reads and writes: saved notes, memories,
Claude session notes, synced files, and its own earlier exchanges with you
(stored as events by the `recall-events` hook).

Three parts:

- `recall serve` (`recall-serve.service`) holds the database and Voyage
  connections and answers on a Unix socket only this user can open
  (`$XDG_RUNTIME_DIR/recall.sock`). A request is one JSON line:
  `{"op": "context", "query": "..."}`. It runs the normal hybrid search (the
  reranker reads 40 candidates) and returns only what the reranker scores at
  0.55 or higher, as short excerpts. On a test set, questions about saved
  material scored 0.6 to 0.9 at the top and unrelated prompts 0.3 to 0.45, so
  small talk gets nothing. A warm request takes about 0.3 to 0.5 seconds.

  A message typed to an assistant is not a search query, so it is turned into
  one to three searches first (`rewrite.py`). A request may carry `folder`, the
  folder the session runs in: a message inside a project rarely names it
  ("could the layout be simpler?"), so the project's name is searched with it.
  A message with two subjects ("fix the chime, and also the backup did not
  run") is also searched one subject at a time, and each subject's best hit
  gets a place before the rest are filled by score.

  `RECALL_REWRITE_MODEL` (unset: off) hands this to a small model, for example
  `claude-haiku-5-5`. It reads the message, the one before it, the folder and
  the profile, and writes up to two more searches in the words a note would
  use ("the speaker" becomes the device's name); they run next to the message
  as typed. When it finds that the message names nothing a note could cover
  ("rename that variable"), nothing is searched. Measured on 56 everyday
  prompts: without it the right note came back for 37 of 46 and 7 of 10
  unrelated prompts stayed quiet; with it 40 of 46 and 10 of 10, at about one
  second more per prompt (1.4 s instead of 0.3 s). Measured again on 2026-12-02,
four runs with it on: all 10 unrelated prompts stayed quiet every time (7
without), and the right note came back for 36 to 40 of 46 (38 without), so
count on the quiet, not on the extra notes; about one call in five ran out
of time and fell back to the plain way. `contrib/prompt-eval/prompt_eval.py`
runs this test against your own prompt set. It needs `ANTHROPIC_API_KEY`
  and sends each message to that API, so an instance whose conversations must
  stay on this machine leaves it off. `RECALL_REWRITE_TIMEOUT` (default 1.5
  seconds) is how long it may take before the plain way is used instead.
  One caller can stay out while the others use it: a request with
  `"rewrite": false` is searched the plain way, and so is every request on
  the second socket `recall serve` opens next to the first
  (`recall-plain.sock`, or `RECALL_SOCKET_PLAIN`). A Hermes profile whose
  chats are private sets that path as `socket` in its `recall.json`.
- `contrib/hermes-memory/recall/` is the Hermes plugin. It needs only the
  socket: no keys, no Python packages. It adds no tools (the MCP server
  provides them). If recall is down or slow, the turn goes on without it. It
  asks for events too, so earlier Hermes exchanges can come back, with two
  things kept out: desktop notifications (excluded inside the search, so they
  take no place among the candidates) and the exchanges of the conversation
  that is asking, which Hermes already has in front of it.
- `recall learn` (`recall-learn.service`) is what turns stored chats into
  memory. See the next section.

Within one conversation the plugin behaves like memory, not like a search
box: an item it handed over is not handed over again on the next turn (the
conversation still has it), and a short follow-up such as "and the other
one?" is searched together with the message before it.

```bash
cp -r contrib/systemd/recall-serve.service{,.d} ~/.config/systemd/user/
cp -r contrib/systemd/recall-learn.service{,.d} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now recall-serve.service recall-learn.service

cp -r contrib/hermes-memory/recall ~/.hermes/plugins/
# ~/.hermes/config.yaml:  memory: provider: 'recall'   then restart Hermes
```

Hermes takes one external provider at a time, so this replaces whichever one
`memory.provider` named; putting the old name back undoes it. Settings and
their defaults are in `contrib/hermes-memory/recall/README.md`.
`hermes memory status` shows what recall has learned and when it last read a
conversation.

## Claude Code memory hooks

Claude Code has no memory-provider interface. Without help it reaches recall
only when the model decides to call a tool. `contrib/claude-hook/` gives it the
same three behaviours the Hermes plugin has, through Claude Code's hooks and
the same socket:

- **Session start:** the profile, and what earlier sessions in this folder
  left open (a worktree counts as its project's folder).
- **Each prompt:** the same `context` lookup, with the same rules: an item is
  added once per conversation, a short follow-up is searched with the prompt
  before it, an acknowledgement or a bare slash command is not searched. Files
  of the project Claude is working in are left out (`exclude_sources`): it
  reads those itself. The folder is sent along (`folder`), so a prompt that
  does not name the project it is typed in is still searched with its name.
- **End of turn:** the prompt and Claude's closing message go to `turn` with
  agent `claude`, so `recall learn` keeps facts from Claude sessions too.

The script needs only the socket and the standard library, and a hook that
fails adds nothing and holds nothing up. Install and settings are in
`contrib/claude-hook/README.md`.

## Learning from Hermes conversations

Storing every exchange is not memory. `recall learn` reads each Hermes
conversation once it has been quiet for 20 minutes and does three things:

- **Facts.** Lasting facts about you, your setup and your decisions become
  memories (tags `memory`, `learned`, `hermes`), the same kind the `remember`
  tool stores, so every assistant finds them.
- **Corrections.** When a new fact replaces an older memory, the older one is
  retired: moved out of `chunks` into the `retired` collection, so no search
  on any instance finds it, and nothing is lost.
- **A record.** A conversation with substance gets a note like a Claude Code
  session does (`session:hermes:<id>`, tags `session-note`, `hermes`), which
  a normal search finds. Hermes exchanges themselves are events, and events
  are left out of a normal search.

```bash
recall learn --dry-run --since 30d   # what would be read, and the estimated cost
recall learn --since 30d             # read the older conversations once
recall learned                       # facts learned so far
recall learned --retired             # memories a newer fact replaced
recall learned --restore memory:0123456789ab
recall learned --profile             # the profile Hermes is given
```

It also keeps a **profile**: about 300 words on who you are, how you like to
be worked with, what you use, your projects and what you did lately, written
from the `user-*` and `feedback-*` notes your assistants keep
(`RECALL_PROFILE_NOTES`, a regex on titles), the head of each `project-*` note
(`RECALL_PROFILE_PROJECTS`), the memories, and the titles of the last two
weeks' session notes. It is rewritten when those change, at most every six
hours. The Hermes plugin puts it in the system prompt, and every MCP client
reads it with the `profile` and `catch_up` tools, so what one assistant knows
about you the others have from the start.

Where the conversations come from: the gateway hook that feeds the event
stream cuts each side of an exchange to 500 characters. That is enough to
search and too little to learn from, so the plugin also hands each finished
exchange, whole, to `recall serve` (`{"op": "turn", ...}`), which keeps it in
the `turns` collection for 120 days. Exchanges that exist only as events
(older ones, and the cloud agent's) are copied in as they are. `turns` is never
searched, and an exchange that looks like it holds a secret is not kept.

Claude Code sessions are read the same way once the hooks are installed
(`contrib/claude-hook/`): its Stop hook hands over each prompt with Claude's
closing message, marked agent `claude`. Only facts are taken from those (tags
`memory`, `learned`, `claude`). `recall sessions` already writes that
session's record from the whole transcript, so no second note is written, and
the model is told that how the code works is not a fact about you.

**Your name in what is stored.** Set `RECALL_OWNER=Ada` in the env file and the
prompts that write stored text name you: learned facts read "Ada runs niri on
CachyOS", session notes and the profile are about Ada, and the example the
`remember` tool shows assistants uses the name too. Without it they say "the
user". Only stored text changes; the instructions that tell an assistant how to
use recall always say "the user", since that assistant is talking to you. The
name is read when a command or service starts, so restart the services after
setting it. Memories already stored are not rewritten.

What the model may decide, and what code decides:

- The model (`RECALL_LEARN_MODEL`, else `RECALL_SUMMARY_MODEL`) proposes facts
  from what you said or what Hermes reports having done at your request, not
  from what was looked up. A second call then checks each proposed fact
  against what recall holds on exactly that fact, and drops what is already
  known.
- Code stores a fact only if it is one sentence of 20 to 400 characters with
  no secret in it and no stored memory already says it (vector similarity
  0.94 or higher). At most six facts are kept and three memories retired per
  conversation read.
- A memory can only be replaced or retired if it was shown to the model in
  that call. Files synced from disk are never changed: when one is out of
  date, the new fact is stored next to it and ranks above it by recency.
- A wrong learned fact is removed like any memory (`forget`, or
  `recall rm memory:...`).

## A private instance

A second recall can know everything the main one knows while nothing it
learns flows back. It has its own database on the same cluster, its own env
file, socket and MCP launcher, and is meant for one Hermes profile.

- `RECALL_DB=private` and `RECALL_READ_DBS=recall`: every write (remember,
  notes, stored exchanges) goes to `private`; search also reads the databases
  in `RECALL_READ_DBS` and never changes them. Only search reads across; lists
  and recent events show the instance's own database.
- `MONGODB_USERNAME` and `MONGODB_PASSWORD` replace any login in
  `MONGODB_URI`, so the env file can hold the bare cluster address and a
  database user of its own. Give that user `readWrite` on `private` and `read`
  on `recall`, and keep the main user off `private`: then Atlas enforces the
  split, not only this code.
- `RECALL_SERVE_STORE=1`: `recall serve` accepts `{"op": "store", ...}` and
  saves a finished exchange in its own database directly. The private instance
  has no Kafka keys, so nothing it stores passes through the event stream (whose
  sink writes to the main database). The Hermes plugin sends exchanges this way
  when the profile's `recall.json` has `"store_turns": true`.

```bash
cp contrib/systemd/recall-serve-private.service ~/.config/systemd/user/
cp contrib/bin/recall-mcp-private ~/.local/bin/
# ~/.config/recall/private.env: RECALL_ENV (its own path), MONGODB_URI, MONGODB_USERNAME,
# MONGODB_PASSWORD, VOYAGE_API_KEY, VOYAGE_MODEL, RECALL_DB, RECALL_READ_DBS, RECALL_SERVE_STORE
recall-pass-run --env-file ~/.config/recall/private.env -- recall init
systemctl --user daemon-reload && systemctl --user enable --now recall-serve-private.service
# In the Hermes profile: recall.json {"socket": "$XDG_RUNTIME_DIR/recall-private.sock", "store_turns": true},
# and its recall MCP server command set to ~/.local/bin/recall-mcp-private.
```

Point nothing else at the private socket or launcher. Check a new setup with a
marker: say a made-up word in the private profile, then look for it in the main
database and in `~/.local/state/recall/spool.jsonl`. Anything that notifies a
phone from that profile can come back as a desktop notification and be stored
by the main instance, so turn those off for the profile.

## How it works

- `sources.py` turns a URL (readability extraction), file, PDF, or stdin
  into text.
- `chunk.py` splits text into ~1500 character paragraph-aware chunks with
  overlap.
- `embed.py` embeds chunks with Voyage (`voyage-4`, 1024 dims). Queries
  use `input_type="query"`, documents use `"document"`; Voyage trains for
  that asymmetry.
- `ingest.py` stores one document per chunk in the `chunks` collection and
  replaces all chunks of a source on re-add.
- `sync.py` compares the files in `sync.toml` with what is stored and saves
  or removes the difference (`recall sync`).
- `sessions.py` turns quiet Claude Code transcripts into session notes;
  `learn.py` turns quiet Hermes conversations into facts, a note and the
  profile; `doctor.py` runs the health checks and decides when to alert;
  `condense.py` finds notes that grew too long and shortens one, keeping the original;
  `serve.py` answers context requests on a local socket.
- `search.py` retrieves 60+ candidates with `$rankFusion` over Atlas Vector
  Search (meaning) and Atlas Search full text on `title` and `text` (exact
  words: names, ids, error strings), reranks them with Voyage `rerank-3`, and
  adds a small recency bonus (`RECALL_RECENCY_WEIGHT`, default 0.05, halving
  every `RECALL_RECENCY_HALF_LIFE_DAYS`, default 30) so the newer of two
  equally relevant chunks wins; feedback adds a bonus of the same size (see
  [Feedback](#feedback)). A session note is a record of one day and is never
  brought up to date, so when a newer source of another kind (a memory, a synced
  note, a saved page) scores within `RECALL_RECORD_MARGIN` of it (default 0.075;
  0 turns this off), the session note is placed just below that source. With
  `RECALL_OWNER` set, the reranker gets the query and each candidate with "the user"
  written as that name: notes kept by assistants say "the user's watch" where a
  question says "Ada's watch", and the reranker otherwise reads them as two people.
  `recall init` creates both indexes, and the
  plain index on tag and date that the lists and counts (memories, events,
  session notes) read from; run it again after an update that adds one. Without
  the text index it falls back to vector search alone and says so on stderr;
  `RECALL_RERANK_MODEL=` (empty) turns reranking off. Scores shown are rerank
  relevance (0 to 1) plus the bonus.
- The rerank runs on the cluster by default: a `$rerank` stage right after
  `$rankFusion` ([Atlas Native Reranking](https://www.mongodb.com/docs/vector-search/query/aggregation-stages/rerank/),
  public preview; switch it on under Project Settings; `rerank-3` needs an M10 or
  larger cluster on MongoDB 9.0+). `RECALL_RERANK_BACKEND=voyage` sends the
  candidates to Voyage's API from recall instead, as before. A cluster that refuses
  `$rerank` (not switched on, model not offered) falls back to Voyage by itself and
  says so once on stderr. Either way it is the same model, and `rerank-3`,
  `rerank-3-lite`, `rerank-2.5` and `rerank-2.5-lite` share the 200M free tokens.

Document shape:

```json
{
  "source": "https://... | file:/abs/path | stdin:<hash>",
  "title": "...",
  "chunk_index": 0,
  "text": "...",
  "embedding": [1024 floats],
  "tags": ["reading"],
  "model": "voyage-4",
  "created_at": ISODate
}
```

## Tests

```bash
uv run pytest -q                           # recall itself
node --test deploy/cloudflare/test/*.js    # the Worker's sign-in and the app's files
```

Neither needs a database, a key or the network. `.github/workflows/tests.yml` runs both
on every pull request and on main.

## Do not change later without re-embedding

`VOYAGE_MODEL` and `VOYAGE_DIMENSIONS`. Vectors from different models are
not comparable, and the index is built for a fixed dimension count. If you
change them, drop the collection, recreate the index, and re-add everything.

One exception: Voyage's 4 series (`voyage-4-lite`, `voyage-4`, `voyage-4-large`)
shares one space. `VOYAGE_DOCUMENT_MODEL` sets the model stored chunks are
embedded with, apart from the one questions use, and `recall reembed` moves
what is already stored to it, in place (`--dry-run` counts first). The same
command moves it back. Measure before keeping it: on this knowledge base
(9,000 chunks, 2026-12-02) `voyage-4-large` for the chunks gave no gain in
`recall eval` (114 answers first against 114 to 115, 121 in the top 5 against
122), because the reranker decides the order and both models put the answer
among its candidates. `voyage-context-4` (chunks embedded with their document
around them) was tried on a local copy the same day and was not better either:
the answer was among the first 40 candidates for 117 questions against 119.

## Vault

`recall vault` is for things you want to find fast but never want in plain
form in a cloud database: ID numbers, a lease, insurance policies, the wifi
password. Entries are encrypted on this machine before upload.

```bash
recall vault add document.pdf --title "Some document" --note "renews 2030" --tag docs
printf 'SSID: x\npassword: y\n' | recall vault add - --title "Home wifi"
recall vault get "some document"       # fuzzy match on title and note
recall vault get "home wifi" --copy    # to clipboard instead of the terminal
recall vault get "lease" --out ~/Downloads/lease.pdf
recall vault list
recall vault rm vault:xxxxxxxxxxxx
```

What leaves the machine: the title, the note, and the ciphertext. Only the
title and note are embedded for search, so document contents are never sent
to the embedding API unless you pass `--embed-content`. Regular `recall
search`, `recall list`, and every agent tool exclude the `vault` tag, so the
assistant cannot see or retrieve vault entries; it will tell you to use
`recall vault get`.

The key is `~/.config/recall/vault.key` (mode 600, created on first use).
**Back it up.** Without it the entries cannot be decrypted by anyone,
including you. Entries are capped at 12 MB each.

`recall help` prints a one-screen cheat sheet of all of the above.

## Metrics

`recall metrics` stores system samples and manual entries in a time series
collection named `metrics` (time field `ts`, meta `{host, kind, name?}`).

```bash
recall metrics init                       # create the time series collection
recall metrics collect                    # one system sample from this machine
recall metrics collect --loop -i 60       # keep sampling every 60 s
recall metrics add sleep_hours 7.5        # manual entry, now
recall metrics add weight_kg 72 --at 2026-10-23T08:00 --note "after run"
recall metrics show --since 24h --bucket hour
recall metrics show --name sleep_hours --since 30d
```

System samples carry `cpu_pct`, `load1/5/15`, `mem_pct`, `mem_used_gb`,
`swap_pct`, `disk_pct.<mount>` (one entry per block device), `cpu_temp`,
`net_rx_gb`, `net_tx_gb`, `procs`, and `uptime_h`. Manual entries carry
`value` and an optional `note`, with the metric name in `meta.name`.

### Collector as a systemd user service

`contrib/systemd/recall-metrics.service` runs `recall metrics collect --loop`
(one sample a minute) as a long-lived service. It is not a one-minute timer
because the env file holds Proton Pass references, and resolving them 1,440
times a day would mean a Proton round trip every minute. Each unit in
`contrib/systemd/` has a `pass-run.conf` drop-in that starts it under
`contrib/bin/recall-pass-run` (`pass-cli run`) with recall's TPM-encrypted
Proton Pass access token.

Secrets setup (Proton Pass):
`~/.config/recall/env` holds `pass://vault/<NAME>/credential` references. Create a
Proton Pass personal access token with read access to that vault, then store it
TPM-encrypted as the systemd credential `recall-pass-token`:

```bash
cp contrib/bin/recall-pass-run contrib/bin/recall-pass-token-store ~/.local/bin/
recall-pass-token-store   # paste the token; it is never echoed or written in plain text
```

Tokens expire (one year at most). After `pass-cli personal-access-token renew`, which
issues a new token string, run `recall-pass-token-store` again. The wrapper keeps its
own `pass-cli` session in `~/.local/state/recall/pass-session` and logs in again only
when the 2-hour token session has ended.

```bash
mkdir -p ~/.config/systemd/user
cp -r contrib/systemd/recall-metrics.service{,.d} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recall-metrics.service
```

The service reads `~/.config/recall/env`, so that file must exist.

### Dashboard

Atlas Charts is activated for the project. The dashboard **recall metrics**
has three continuous-line charts against `recall.metrics`: CPU and memory
percent, CPU temperature, and load average. Add more from the Visualization
section of the Atlas project by dragging `ts` to the X axis and any numeric
field to the Y axis.

## Agent

`recall chat` is Claude with the knowledge base and metrics as tools, plus
a memory it writes to itself. `recall ask "..."` is the one-shot form.

```bash
recall ask "what did I save about niri config reloading?"
recall chat
```

Needs `ANTHROPIC_API_KEY` in the env file. Model and effort come from
`RECALL_MODEL` (default `claude-opus-5-5`) and `RECALL_EFFORT` (default
`medium`).

Tools the model can call: `search_knowledge`, `remember`, `forget`,
`list_memories`, `list_sources`, `save_source`, `metrics_summary`,
`metrics_manual`, `record_metric`.

How memory works:

- A memory is a single chunk in the same `chunks` collection, tagged
  `memory` with source `memory:<id>`, so `search_knowledge` (and
  `recall search`) finds it alongside saved articles.
- The system prompt tells the model to search before answering personal
  questions and to call `remember` when you state something durable.
- When a chat ends, the agent gets one extra turn to store anything worth
  keeping, then the whole transcript is saved to the `sessions` collection
  with a one-line summary. `--no-save` skips both.

Each search or remember is one Voyage embedding call. With an Atlas-issued
key that is not a concern; a standalone Voyage key without a payment
method is limited to 3 calls a minute and makes a chatty session stall.

Implementation notes (`src/recall/agent/`): a manual loop over
`client.beta.messages.stream` so text streams while tools run; the system
prompt carries a cache breakpoint and the tool list has a fixed order so the
prefix caches; the current time and host are prepended to each user turn
rather than placed in the system prompt, which would defeat the cache;
`fallbacks="default"` is enabled so a safety-classifier decline is retried
on a fallback model inside the same call; assistant content, including
thinking blocks, is passed back unchanged.

## MCP server

`recall mcp` serves recall over MCP (stdio; for HTTP see [Online](#online)), so Claude Code, Codex, Kiro,
Copilot, Cursor and Hermes can search and save directly. Each client starts
its own copy. Tools: `profile`, `catch_up`, `search`, `remember`, `forget`, `feedback`, `list_memories`, `create_room`, `list_rooms`,
`list_sources`, `save_url_or_file`, `save_note`, `recent_events`,
`metrics_summary`, `metrics_manual`, `record_metric`, `open_items`, `close_open_item`,
`reopen_open_item`. They share their code
with the `recall chat` agent. The vault is not reachable: search excludes it
and no tool touches it.

Besides tools it offers three prompts, which clients show as commands (in Claude Code,
`/mcp__recall__setup_memory`):

- `setup_memory(host)`, for `claude-code`, `claude-ai`, `cursor` or `codex`: standing rules
  that tell an assistant when to read and save recall, and which file they go in. The model
  writes them there, or shows them to paste. For Claude Code it also points to the hooks below,
  which do the same without relying on the model.
- `catch_up(days)`: the profile and recent sessions, with a request to say where things stand.
- `what_do_you_know(topic)`: search results on one topic, with a request to summarize them.

and two resources, so a client can attach something by address: `memory://<id>` (a memory
by its id without the `memory:` prefix, live or retired, with what it replaced or what
replaced it) and `recall://profile`. Online, prompts and resources need `recall:read`, as
the read tools do.

`remember` takes an optional `replaces` (a `memory:` id) for corrections: the new fact
is stored, and the memory it corrects is retired the way `recall learn` retires one,
out of search but kept, so `recall learned --retired` lists it and `--restore` brings
it back. Only memories can be replaced, not notes or saved pages. Retiring can be
undone, so it needs only `recall:write`, and agent keys may use it; `forget` still
needs `recall:forget`. `recall remember "..." --replaces memory:...` does the same
from a terminal.

`remember` and `save_note` refuse text that looks like it holds a secret (the same
patterns folder sync uses), here, online and in the app, and say which kind and on
which line; such things belong in the vault. `recall add` does not check: a page or
file you add yourself often shows an example key or connection string.

Results are kept small for the calling model's context: `search` returns 5
hits as 700-character excerpts around the matching words (`full=true` for
whole chunks), and `recent_events` folds notifications that share a title
into one line with a count, the time span, and the latest detail.

The `catch_up` tool defaults to six sessions from seven days. It includes the newest
session, favors work that needs a decision or follow-up and spreads the selection
across projects. Ask for `full=true` for the whole window, `with_profile=true` for
profile context, or use `profile` for the full profile. A project handoff skips
the personal profile and matches the project folder or, for sessions without
a folder, the project name in the title.

Ask “show my recall dashboard” in the online plugin for next steps, a timeline
with decisions, and editable memory cards. The dashboard previews up to 60 open
items, 60 sessions and 30 memory groups from the latest 100 records. The day
window applies to sessions and tasks. Full card text travels in the component
metadata. The chat receives counts and three suggested actions. Confirm before
closing an item or forgetting a record. Edits keep the original in retired
memories. Forgetting permanently removes the selected record.

Use `project="recall"` with `remember`, `list_memories` and `search` for memories
tagged `project:recall`. Use ordinary search for older, untagged material. Projects
are filters within an account. Use rooms for separate sharing permissions.
A direct statement can be marked `confidence="confirmed"`. Inferences and learned
facts are labeled inferred. Older facts without evidence labels are unverified.
These labels describe provenance and are independent of search relevance.

Saving identical text with the same tags reuses the existing id. The personal list
groups repeated text within a project and keeps the other ids. Simple statements
about the same property with different values are flagged for review. No conflicting
record is automatically retired by this check.

Because `~/.config/recall/env` holds Proton Pass references, clients launch
`contrib/bin/recall-mcp`, which starts `recall mcp` under `recall-pass-run`
with the TPM-encrypted Proton Pass token (the same way the services start).
Startup takes about 2 seconds.

```bash
cp contrib/bin/recall-mcp ~/.local/bin/
claude mcp add --scope user recall -- ~/.local/bin/recall-mcp
codex mcp add recall -- ~/.local/bin/recall-mcp
```

Other clients take the same command (`~/.local/bin/recall-mcp`, no
arguments) in their MCP settings.

## Rooms

A room is a pool of memories kept apart from your own, which several assistants share by
naming it. Make one with `recall rooms --create claude --purpose "what Claude sessions share"`
(or the `create_room` tool, owner only); `recall rooms` lists them with their counts.

- `search`, `remember` and `list_memories` take `room=`. A room is searched alone: none of
  your own material comes along, and without `room=` nothing of any room does. Your lists,
  profile, catch-up and `recall learn` never see room memories.
- A room's memories are ordinary memory chunks tagged `room` and `room:<name>`, so no new
  index is needed. `replaces` works inside a room, never across the line.
- Your own sign-in and every assistant on this machine reach every room. For an agent that
  should reach only rooms, add `:rooms=name` (or `:rooms=a+b`) to its entry in
  `RECALL_AGENT_KEYS`, e.g. `cloud:<hex>:rooms=claude`. Such a key reaches `search`,
  `remember` and `list_memories` and nothing else, only inside its rooms (with one room it
  is filled in); not your memories, profile, events, open items, vault, prompts or resources,
  and not `/serve`.
- For Claude sessions: create the `claude` room, then tell them in their standing
  instructions (CLAUDE.md, a Project's instructions) to keep working notes about your
  projects there with `room="claude"` and personal facts in your own memory. A Claude that
  runs without your sign-in gets a key limited to `rooms=claude`.

### Sharing a room with another account

A room can be shared with another [account](#accounts) (or the owner with an account):

```bash
recall rooms --invite claude          # prints a code, rinv_..., good once for 7 days
recall rooms --join rinv_... --as bayar   # on the other side; --as when the name is taken
recall rooms --members claude         # who else uses it
recall rooms --room claude --remove-member <user id>
recall rooms --leave bayar            # the member's side
```

The same as tools: `invite_to_room`, `join_room`, `room_members`, `remove_from_room`,
`leave_room` (people's own sign-ins only, never an agent key).

- The room stays in the database of the account that made it (its host). The member gets
  a link under a name of its own, and `search`, `remember` and `list_memories` with that
  name run on the host's database, inside the room alone. Nothing else of the host's is
  reachable, and the member's own memory never mixes in.
- Each call checks the host still lists the member, so removal and leaving take effect at
  once. Only the host invites; a joined room cannot be passed on. What anyone wrote in the
  room stays there.
- Only the SHA-256 of an invite code is stored, in the owner's database (`room_invites`),
  where every account can find it. Deleting an account takes it out of every room and drops
  every link to its rooms.

## Online

`recall mcp-online` serves the same tools over HTTP, so apps that are not on this
machine (claude.ai, a phone, another computer) can use recall after a sign-in. It
listens on `127.0.0.1:8791`; a tunnel publishes it at `RECALL_ONLINE_URL`.

recall is only the resource server. An authorization server (Descope) signs you in,
registers the apps and issues access tokens; recall issues nothing and stores no
client secrets. For every request it checks the token's signature against the
authorization server's published keys, the issuer, the audience (the public
address), the expiry, and that the signed-in user is listed in
`RECALL_ONLINE_SUBJECTS` or has an [account](#accounts). A valid token for any other
user is refused. Each token
must also carry the three permissions `recall:read`, `recall:write` and
`recall:forget`; every tool checks its own again.

`save_url_or_file` is not offered online: it makes this machine fetch any address
or read any file path it is given. The vault tools are online only, behind the
owner's sign-in. Each list, open or save also requires a separate MCP form
approval. Clients without form support cannot perform these operations. Use the
local vault commands in that case. Ordinary searches and the dashboard exclude
vault entries.

An agent that cannot sign in through a browser (a Hermes in the cloud)
gets an agent key instead: a random string starting `rk_` that the agent makes
and keeps itself. The server knows only its SHA-256, in
`RECALL_AGENT_KEYS=name:<hex>[,name2:<hex>]`. An agent key may search and save but
never forget or open the vault; those tools refuse it. The same check guards
`POST /serve`, which takes `recall serve`'s requests (`ping`, `context`, `profile`,
`status`, `turn`; not `store`) so a Hermes memory provider can work over HTTPS:

```bash
# on the agent's machine, keep the key; send only the hash
python3 -c "import secrets;print('RECALL_AGENT_KEY=rk_'+secrets.token_urlsafe(40))" >> .env
# Hermes there: recall.json {"url": "https://name.example/serve"}, and an MCP server
#   url: https://name.example/mcp   headers: {Authorization: "Bearer ${RECALL_AGENT_KEY}"}
```

```bash
# ~/.config/recall/online.env (no secrets):
#   RECALL_ONLINE_URL=https://name.example/mcp
#   RECALL_ONLINE_ISSUER=https://api.descope.com/v1/apps/<project id>
#   RECALL_ONLINE_SUBJECTS=<your Descope user id>
cp contrib/systemd/recall-online.service ~/.config/systemd/user/
cp -r contrib/systemd/recall-online.service.d ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now recall-online.service
curl -i -X POST http://127.0.0.1:8791/mcp     # 401 with a pointer to the sign-in
```

At the authorization server: an MCP server whose URL is exactly
`RECALL_ONLINE_URL` (it becomes the token's audience), the three scopes above,
and client registration (CIMD, DCR) switched on so apps can register themselves.
Keep sign-up closed; the allow-list is the second lock, not the only one.

### Accounts

Someone else (or a second sign-in of your own, to try it) can have a recall of their own
on the same server. Once they have signed in at the authorization server, the server logs
their user id when it refuses them; add it:

```bash
recall accounts --add <user id> --note "who this is"   # makes their database and its indexes
recall accounts                                        # who has one
recall accounts --remove <user id> --yes               # takes them out and drops their database
```

- Each account is its own database on the same cluster, `recall_u_<12 hex of the user
  id's SHA-256>`, with the same collections and indexes. Every request from that sign-in
  reads and writes only there, and searches nothing else (not `RECALL_READ_DBS`). Your
  tools see nothing of theirs.
- An account gets the memory tools: `search`, `remember`, `forget`, `feedback`,
  `list_memories`, `list_sources`, `save_note`, its own rooms, and the `setup_memory`
  and `what_do_you_know` prompts. Everything about your machine and life stays yours:
  profile, catch-up, open items, events, metrics, the vault and `/serve`.
- In the app it sees home, search, memories and sources; `DELETE /api/v1/me` with
  `{"confirm": "DELETE"}` deletes its own account and everything in it.
- `RECALL_MEMBER_DAILY_CALLS` caps the calls an account makes per day (UTC); `0`, the
  default, means no cap. Its searches and saves use your Voyage key.
- The registry is the `accounts` collection in your database. A lookup is reused for 30
  seconds, so a removed account can go on for that long. The database user needs to
  create and drop databases (Atlas: `readWriteAnyDatabase`), and every account's
  database adds two Atlas Search indexes to the cluster.

### Web API (for the recall app)

The same server answers a small JSON API under `/api/v1` (`src/recall/api.py`), which
the recall app uses. It follows the rules above: every request carries an access
token, checked exactly as for MCP, and each route needs its permission.

| Route | Permission | What it returns or does |
|---|---|---|
| `GET /me` | any | who is signed in, and `role`: `owner`, or `member` for an [account](#accounts) |
| `DELETE /me` `{confirm: "DELETE"}` | forget | an account deletes itself and everything in it (never the owner's) |
| `GET /status` | read | counts: memories, learned, retired, exchanges waiting |
| `GET /search?q=&limit=&tags=&events=1&full=1` | read | hits with kind, score, date and an excerpt |
| `POST /search` `{q, limit, tags, events, full}` | read | the same search; the question stays out of request logs |
| `GET /memories?limit=&learned=1` | read | recent memories |
| `POST /memories` `{fact, tags, replaces}` | write | stores one fact; `replaces` (a memory id, optional) retires the memory it corrects |
| `DELETE /memories/{id}` | forget | deletes one memory |
| `POST /feedback` `{source, helpful, query, why}` | write | says a search hit helped or misled (see [Feedback](#feedback)) |
| `GET /retired`, `POST /retired/{id}/restore` | read, write | memories a newer fact replaced; put one back |
| `POST /notes` `{text, title, tags}` | write | saves a note |
| `GET /sources`, `GET /source?id=` | read | what is saved; one source's text |
| `GET /events?since=24h&source=` | read | notifications, digests and Hermes chats, newest first |
| `GET /events/counts?since=24h` | read | how many events arrived, by kind |
| `GET /profile` | read | the standing profile |
| `GET /open?days=` | read | what sessions left open and nothing has closed, by session, each item with its id and kind, and a count per kind |
| `POST /open/{id}/done` `{how, why}` | write | takes one item off the list (`how`: done or dropped; both fields optional) |
| `POST /open/{id}/reopen` | write | puts a closed item back |
| `GET /open/closed` | read | the latest closures: how, why, and what closed each |

Vault entries are never returned. The app's pages do not hold a token: the Cloudflare
Worker signs the user in and adds the token to each request (see
`deploy/cloudflare/README.md`).

### The recall app

A small web app for a phone or a desktop, served from the same address
(`deploy/cloudflare/app`, plain HTML, CSS and JavaScript, no build step). Home has a
save box and tiles for memories, sources, what was learned lately, the last day's
events and what is waiting to be read; the other pages search, list memories (forget,
restore), show the timeline, the sources and one saved item. The Open page lists what
sessions left open, your own steps first and the other kinds one tap away, with a Done
button on each item and the closed ones under Closed, where Reopen puts one back. It can be added to the
home screen. `node deploy/cloudflare/preview.mjs` opens it on this machine with sample
data and no sign-in.

### Saving by mail

The online server can have an address of its own (`deploy/cloudflare`, "Saving by mail").
What is sent there is saved (`src/recall/mail.py`):

- The text of a mail becomes a note titled by its subject, tagged `email`. Forwarding a
  mail keeps it as it arrived.
- A mail whose whole text is one link saves the page behind the link, as
  `recall add <url>` does. This is the way to save a page from a phone.
- Each attachment (up to 10 of 10 MB) becomes a source of its own, tagged `attachment`:
  a PDF or a text file by what it says, anything else by its name and the mail it came
  with. The file itself is kept as it arrived (an R2 bucket only the Worker reads), and
  the item's page in the apps has "Open the original". A PDF or a picture opens in
  place; any other kind is handed over as a download.

Only the addresses in `RECALL_MAIL_FROM` may save, and only mail the receiver found
authentic: an AgentMail inbox hands over nothing it could not authenticate, and for a
receiver that only marks its verdict recall reads the first `Authentication-Results`
header, the one the receiving server put on top, and nothing the sender wrote. Mail
from anyone else, mail over 10 MB, and text that looks like it holds a secret are
refused: the message gets the label `recall-refused` in the inbox and the reason is
in the Worker's log. A saved mail gets `recall-saved`, within about five minutes. An attachment whose
text looks like it holds a secret (an EIN on an invoice counts) is left out while the
rest of the mail is saved; the vault is the place for it.

## Event stream (Confluent Kafka)

Events flow into the `events_raw` topic on the Confluent Cloud cluster
`recall-events` (Avro, schemas registered by Flink), and `recall stream sink`
embeds them and upserts them into `chunks` tagged `event`, so `recall search`
finds them. Secrets come from `~/.config/recall/env` (Proton Pass `pass://`
references), so every service runs under `recall-pass-run --env-file`.

| Command | Service | What it does |
|---|---|---|
| `recall stream notify` | `recall-notify` | desktop notifications to Kafka (one-time codes dropped) |
| `recall stream spool` | `recall-spool` | lines that local programs append to `~/.local/state/recall/spool.jsonl` to Kafka |
| `recall stream sink` | `recall-sink` | Kafka (events and hourly digests) to Atlas with embeddings |
| `recall stream send TEXT` | | one test event |

A Flink statement (`contrib/flink/events_digest.sql`) also writes one row per hour
and source to `events_digest`: how many events there were, from which apps, and the
start of each. The sink stores each row as one event with the tags `event` and
`digest` (source `event:digest:<source>:<hour>`), so "what happened this morning"
finds a few summaries instead of hundreds of single notifications.

Events stay out of plain `recall search` and the agent's `search_knowledge`
so they don't bury saved material. Use `recall search --events`, or any
`--tag` (`--tag hermes`); the agent passes `include_events` for "what happened
recently" questions.

### Notification noise

`recall stream notify` and `recall stream sink` drop notifications that match a
drop rule, and repeats of the same app and text within 7 days. Tether replays
the phone's history on every reconnect, so before this filter two thirds of
stored notifications were copies. Built-in rules (`src/recall/stream/noise.py`)
cover screenshots, saved logins, app updates, test popups, keyring prompts,
and "% off" promos. Add your own in `~/.config/recall/noise.toml`; the example
`contrib/noise.example.toml` drops phone feeds and promos and keeps money and
health alerts off the cloud.

```bash
cp contrib/noise.example.toml ~/.config/recall/noise.toml
systemctl --user restart recall-notify recall-sink
recall stream purge                       # dry run: what would be dropped, by reason
recall stream purge --yes                 # delete it
recall stream purge --yes --retention-days 90   # and expire notifications after 90 days
```

### Hermes

`contrib/hermes-hook/recall-events/` is a Hermes gateway hook on `agent:end`.
It holds no secrets: it appends each exchange (message and reply, 500 chars
each) to the spool, and `recall-spool` produces it.

```sh
cp -r contrib/hermes-hook/recall-events ~/.hermes/hooks/
hermes gateway restart
```

Install `contrib/systemd/recall-spool.service` with the same `pass-run.conf`
drop-in as `recall-sink`.

a cloud-hosted Hermes can't reach the desktop's spool and has no
Kafka client, so `contrib/hermes-hook/cloud-recall-events/` posts plain JSON to
the `events_inbox` topic with the Confluent Cloud REST API (which can't produce
Avro). Its API key belongs to a service account that may only WRITE
`events_inbox`. `recall stream sink` reads `events_inbox` as JSON next to the
Avro `events_raw`, with the same checks as the spool. Settings go in the cloud agent's
`.env`: `RECALL_EVENTS_URL`
(`https://<cluster>.<region>.aws.confluent.cloud/kafka/v3/clusters/<cluster-id>/topics/events_inbox/records`),
`RECALL_EVENTS_KEY`, `RECALL_EVENTS_SECRET`.
