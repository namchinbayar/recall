# recall memory hooks for Claude Code

Makes recall Claude Code's memory without the model having to ask: each
session starts with recall's profile of you and what earlier sessions in the
folder left open, each prompt gets the few items recall holds on it, and each
finished exchange goes to `recall learn`.

It needs `recall serve` running (`recall-serve.service`) and nothing else: no
key, no Python packages. With `recall-learn.service` running too, recall keeps
the lasting facts from Claude sessions as memories.

```bash
install -m 755 contrib/claude-hook/recall_claude_hook.py ~/.local/bin/recall-claude-hook
```

Then merge `settings.example.json` into `~/.claude/settings.json` (and into the
settings file of any other Claude config folder you use). Hooks are read when a
session starts, so sessions already open keep running without them.

| hook | event | what it does | waits? |
|---|---|---|---|
| `start` | SessionStart | adds the profile and this folder's open items | under 0.2 s |
| `prompt` | UserPromptSubmit | adds what recall holds on the prompt | 0.3 to 0.5 s warm (about 1.4 s when `recall serve` has `RECALL_REWRITE_MODEL` set), 3 s at most |
| `stop` | Stop | hands the exchange to recall for learning | no (`async`) |

Optional settings in `~/.config/recall/claude-hook.toml`:

| key | default | meaning |
|---|---|---|
| `owner` | `the user` | how the added text names you (`RECALL_OWNER` is read too) |
| `limit` | 4 | most items added to a prompt |
| `min_score` | 0.55 | reranker score an item needs (0 to 1); raise it if unrelated notes show up |
| `max_chars` | 400 | length of each excerpt |
| `timeout` | 3.0 | seconds to wait for recall before the prompt goes on without it |
| `include_events` | true | also recall earlier Hermes exchanges |
| `exclude_tags` | `["desktop-notification", "digest"]` | never recall items with these tags |
| `profile` | true | start each session with recall's profile of you |
| `open_items` | 6 | most open items shown from this folder's earlier sessions; 0 for none |
| `skip_project_files` | true | leave the files of the folder Claude is working in out of what a prompt recalls |
| `learn` | true | hand each finished exchange to recall for `recall learn` |
| `socket` | `$XDG_RUNTIME_DIR/recall.sock` | which `recall serve` to ask |

How it behaves:

- In one conversation an item is added once, and a short follow-up is searched
  together with the prompt before it. What a conversation was given is kept in
  `$XDG_RUNTIME_DIR/recall-claude/<session id>.json`; after a compaction or
  `/clear` the list starts over, since the conversation no longer holds the
  items.
- An acknowledgement ("ok", "continue"), a short reply to Claude's own question
  ("Yes, fix it"), a bare slash command and text the app itself submits (task
  notices) are not searched.
- Files of the project Claude is working in are not recalled, since it reads
  them itself; their places go to memories and past sessions. A worktree
  counts as its project. A session in the home folder recalls everything.
- For learning, recall gets your prompts and Claude's closing message of the
  turn, not the tool calls in between. Only facts are taken; `recall sessions`
  writes the session's record from the transcript. Each quiet session with
  something said costs up to two calls to the learning model.
- If recall is down or slow, nothing is added and nothing waits. The reason is
  on stderr, which Claude Code shows in its debug log (`claude --debug`).
- Sessions another program drives through the SDK (entry points starting with
  `sdk`, such as `claude -p`) are left alone. `RECALL_HOOK=on` includes them;
  `RECALL_HOOK=off` turns the hooks off for one process.
- Sub-agents get no recall and are not learned from: these three events do not
  fire for them.

To try it without installing:

```bash
echo '{"session_id":"try-1","prompt":"what do I use for backups?"}' | contrib/claude-hook/recall_claude_hook.py prompt
```
