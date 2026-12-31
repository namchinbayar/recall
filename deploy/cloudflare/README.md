# recall online on Cloudflare

A Worker (`src/index.js`) in front of one container that runs `recall mcp-online`
(`Dockerfile`, built from the repository root). The Worker forwards MCP requests
unchanged; recall checks the sign-in. A timer keeps the container running.

For the recall app the Worker also does the sign-in (`src/session.js`):

- `GET /auth/login` sends the browser to the authorization server (code flow with
  PKCE). The Worker is a public client with no secret, identified by the document it
  serves at `/oauth/client.json` (a Client ID Metadata Document), so nothing is
  registered by hand.
- `GET /auth/callback` exchanges the code, asks recall whether it accepts the user,
  and stores the tokens in the Durable Object's storage. The browser gets a random
  session id in an HttpOnly cookie, never a token.
- `/api/*` requests with that cookie are forwarded with the session's access token,
  refreshed when it is about to expire. A refused refresh ends the session; when the
  sign-in service only fails to answer (5xx, 429) the session is kept and the request
  gets a 503 to try again. Requests that change something must carry the
  `X-Recall-App` header and come from this site. A request with its own
  `Authorization` header is forwarded as it is.
- `POST /auth/logout` ends the session and revokes its refresh token.
- The iPhone app (`the companion iOS app`) signs in through the system sign-in sheet:
  `GET /auth/login?app=<challenge>` runs the same sign-in, but the callback sends the
  sheet to the app's own address (`RECALL_APP_REDIRECT`, such as
  `com.example.recall://signed-in?code=…`) with a one-time code instead of setting
  the cookie. Without that setting the app's sign-in is refused. The app posts that code and the verifier behind its challenge to
  `POST /auth/app/exchange` (with the `X-Recall-App` header) within two minutes and gets
  the session id, which it then sends as the `__Host-recall` cookie. A wrong verifier
  ends that session; the tokens never leave the Worker.

The app itself is the files in `app/`, served by Cloudflare as static assets (the
`assets` block in `wrangler.jsonc`) without running the Worker. Every page address
gets `index.html`; the paths under `run_worker_first` (the MCP endpoint, `/api`, the
sign-in) always go to the Worker. `app/_headers` sets the security headers: the pages
load nothing from other sites and run no inline script, and Trusted Types are required,
so a string cannot be written into the page as HTML or handed over as a script's
address except through the one policy the app names (`recall`, which knows `/sw.js`).
`app/sw.js` keeps the app's own files on the device so it opens offline; it never
stores what recall returns.

What a browser blocks under those headers it reports to `/reports`
(`src/reports.js`). The Worker writes each report to its log as one `browser-report`
line, cut down first: page addresses lose their query, and a Trusted Types report
keeps the name of the place that was written to, not the text. Reports about the two
scripts Cloudflare itself adds to every page (its analytics beacon and a bot-detection
snippet, both refused by the policy) are left out. Nothing is stored. Read
them with `wrangler tail recall-online --search browser-report`, or in the Worker's
logs in the dashboard. A browser only sends these reports over HTTPS, so
`preview.mjs` never receives one.

```bash
node preview.mjs     # the app on http://127.0.0.1:8793 with sample data and no sign-in
node preview.mjs --api http://127.0.0.1:8791 --token <token>   # against a real recall server
```

`node --test deploy/cloudflare/test/*.js` runs the sign-in tests and checks that the app's
files, the offline list and the Worker's paths agree.

Settings are Worker secrets, none are in this repository:

| Name | What |
|---|---|
| `RECALL_ONLINE_URL`, `RECALL_ONLINE_ISSUER`, `RECALL_ONLINE_SUBJECTS` | as in the main README, "Online" |
| `MONGODB_URI` | the cluster address without a login |
| `MONGODB_USERNAME`, `MONGODB_PASSWORD` | a database user limited to the recall database |
| `VOYAGE_API_KEY`, `VOYAGE_MODEL` | embeddings |
| `RECALL_AGENT_KEYS` | `name:<sha256 of the key>` per agent key (not secret: only hashes); main README, "Online" |
| `SENTRY_DSN` | optional: the DSN of a Sentry project. The container then reports errors, traces and warning logs, never note text, queries or tool inputs (`src/recall/telemetry.py`). Not secret, but kept out of the repository |
| `RECALL_OWNER` | optional: your name, as the `remember` example should write it; main README, "Learning from Hermes conversations" |
| `RECALL_APP_REDIRECT` | optional: where the iPhone app's sign-in comes back to, the app's URL scheme (which needs a period in it) followed by `://signed-in`, such as `com.example.recall://signed-in`. Not secret. Leave it out when there is no iPhone app |

The container's outbound address is not fixed, so the database's IP access list
must allow any address; the database user's password is then the lock.

```bash
wrangler secret put MONGODB_PASSWORD --name recall-online   # typed, not stored anywhere else
wrangler secret put VOYAGE_API_KEY --name recall-online
# the vault key, so the signed-in owner can use the vault_* tools (read from the desktop, never typed or printed)
wrangler secret put RECALL_VAULT_SECRET --name recall-online < ~/.config/recall/vault.key
./deploy.sh        # builds with podman, pushes the image, deploys the Worker
curl https://recall.example.com/healthz    # {"ok":true}
```

### Saving by mail

The main README, "Saving by mail", says what a mail becomes. recall's address is an
AgentMail inbox. Every five minutes, on the timer that keeps the container awake, the
Worker asks AgentMail for the inbox's unread mail (`src/mail.js`, `collectMail`),
hands each message whole to recall in the container, and labels it in the inbox:
`recall-saved`, or `recall-refused` when recall would not take it (the reason is in
the Worker's log). A mail recall could not take just then stays unread for the next
round. AgentMail leaves mail it could not authenticate, spam and blocked senders out
of what it lists, so those never arrive.

Settings:

| Name | What it is |
| --- | --- |
| `RECALL_MAIL_INBOX` | the inbox's address (`settings.local.json`) |
| `RECALL_MAIL_FROM` | the addresses that may save, comma separated (`settings.local.json`); without it every mail is refused |
| `AGENTMAIL_API_KEY` | a secret: `wrangler secret put AGENTMAIL_API_KEY --name recall-online`. It only needs to read and label messages of that inbox |

Without `RECALL_MAIL_INBOX` or the key nothing is asked. The Worker and its container
share a key made anew each time the container starts (`RECALL_INTERNAL_KEY`, kept in
the Durable Object's storage); it is how recall knows a mail was handed over by this
Worker. `/internal/*` is never answered from outside.

Attachments are kept in the R2 bucket `recall-originals` (binding `ORIGINALS`,
commented out in `wrangler.jsonc` until R2 is switched on for the account and
`wrangler r2 bucket create recall-originals` has run). Without the bucket an
attachment is still saved by what it says, with no original to open. A kept file is
served at `/api/v1/original?key=...` to the owner's sign-in only (the app's session
or a sign-in token; an agent key is refused).

The Worker also has an `email` handler for Cloudflare Email Routing (`addresses` in
`wrangler.jsonc`, commented out). It is not used: Email Routing takes over a zone's
own MX records ("Non-Cloudflare MX records exist", error 2008) and a subdomain can
only be added once the apex is onboarded, so it cannot serve a domain whose mail is
at another provider (checked 2026-12-02: onboarding the apex would have replaced
its MX and SPF records).

`CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_BROWSER_TOKEN` (a secret; a token with the
"Browser Run - Edit" permission) are passed to the container when set, so a mailed
link to a page that needs a browser is read in one. `BRIGHTDATA_API_KEY` (a secret) and,
when the zone is not called `web_unlocker`, `BRIGHTDATA_ZONE` are passed the same way, for
a page that refuses both, for long posts on X, and for videos YouTube refuses to show a server.

`deploy.sh` uses podman, so no root daemon is needed. wrangler's own build works only
with Docker: with podman the pushed image gets a different digest than the one wrangler
asks Cloudflare for, so the script pushes the image itself and deploys by that digest.
`podman-for-wrangler` is a wrapper for `wrangler deploy --dry-run` and local checks.

`deploy.sh` deploys only a clean checkout of main, so what runs is always a commit
on main and one branch's deploy cannot replace another's work (merge first;
`RECALL_DEPLOY_ANY_BRANCH=1` skips the branch check in an emergency). It sets
`RELEASE` to that commit, and a running container is replaced when `RELEASE`
changes, so a new commit restarts it with the new image. After changing only a
secret, `RECALL_RESTART=1 ./deploy.sh` restarts it on the same commit. The deployed
version carries the commit as its tag: `wrangler deployments list --name recall-online`.
