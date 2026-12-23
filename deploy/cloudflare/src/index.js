// The Worker in front of recall's online server (the MCP endpoint and the app's web API).
//
// Every request goes to one Durable Object, which runs one container (the image built from
// ../Dockerfile). MCP requests are forwarded unchanged: recall itself checks the sign-in and
// this Worker adds no access of its own. For the recall app the Worker also does the sign-in
// (session.js): it keeps the app's tokens, and adds one to each /api request that arrives
// with the app's session cookie. recall checks that token like any other. A timer keeps the
// container running so the first request after a quiet spell does not wait for a start.
import { DurableObject } from "cloudflare:workers";
import { MAIL_PATH, ORIGINAL_PATH, bytesOf, collectMail, isOriginalKey, originalHeaders, receiveMail } from "./mail.js";
import { REPORTS_PATH, receive } from "./reports.js";
import { COOKIE, Sessions, Unavailable } from "./session.js";

const PORT = 8791;
const INSTANCE = "basic";
const IDLE_MS = 6 * 60 * 60 * 1000; // the longest inactivity timeout Cloudflare allows
const KEEPALIVE_MS = 5 * 60 * 1000;
const START_TRIES = 90; // about 90 seconds for the first start
const SWEEP_MS = 60 * 60 * 1000; // how often ended sessions are cleared out
const MAX_BODY = 400_000; // bytes of one app request, the same limit recall applies

const json = (body, status, headers = {}) =>
	Response.json(body, { status, headers: { "cache-control": "no-store", ...headers } });

// Worker settings and secrets handed to the container as environment variables.
const SETTINGS = [
	"RECALL_ONLINE_URL", "RECALL_ONLINE_ISSUER", "RECALL_ONLINE_SUBJECTS",
	"MONGODB_URI", "MONGODB_USERNAME", "MONGODB_PASSWORD",
	"VOYAGE_API_KEY", "VOYAGE_MODEL", "VOYAGE_BASE_URL", "RECALL_DB",
	"RECALL_VAULT_SECRET", "RECALL_AGENT_KEYS", "RECALL_OWNER",
	"RECALL_MAIL_FROM", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_BROWSER_TOKEN",
	"BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE",
	"SENTRY_DSN", "RELEASE",
];

export class RecallServer extends DurableObject {
	starting;
	sessions;
	swept = 0;

	constructor(ctx, env) {
		super(ctx, env);
		if (env.RECALL_ONLINE_ISSUER && env.RECALL_ONLINE_URL) {
			this.sessions = new Sessions({
				store: ctx.storage,
				issuer: env.RECALL_ONLINE_ISSUER,
				resource: env.RECALL_ONLINE_URL,
				appRedirect: env.RECALL_APP_REDIRECT,
				allowed: (token) => this.userOf(token),
			});
		}
		if (ctx.container.running) {
			// The timeout does not survive a restart of this object; set it again.
			void ctx.blockConcurrencyWhile(() => ctx.container.setInactivityTimeout(IDLE_MS));
		}
	}

	async fetch(request) {
		if (this.sessions) {
			const answer = await this.sessions.handle(request); // the sign-in pages
			if (answer) return answer;
			// The app's requests carry a cookie. A request with its own token is forwarded as it is.
			const path = new URL(request.url).pathname;
			if (path === ORIGINAL_PATH) return this.original(request);
			if (path.startsWith("/api/") && !request.headers.has("authorization")) return this.api(request);
		}
		await this.ready();
		return this.send(request);
	}

	// A request from the app: find its session and forward it with that session's token.
	async api(request) {
		try {
			return await this.forApp(request);
		} catch (error) {
			if (!(error instanceof Unavailable)) throw error;
			// The session is kept, so the app only has to ask again.
			return json({ error: "the sign-in service is not answering; try again in a moment" }, 503, { "retry-after": "10" });
		}
	}

	async forApp(request) {
		if (!this.sessions.fromApp(request)) return json({ error: "this request did not come from the recall app" }, 403);
		const session = await this.sessions.access(request);
		if (!session) return json({ error: "sign in first" }, 401);
		const body = request.method === "GET" || request.method === "HEAD" ? undefined : await request.arrayBuffer();
		if (body && body.byteLength > MAX_BODY) return json({ error: "the request is too large" }, 413);
		await this.ready();
		let answer = await this.send(request, session.token, body);
		if (answer.status === 401) {
			// recall no longer accepts the token (it can expire early): get a new one and try once more.
			const renewed = await this.sessions.refresh(session.id);
			if (!renewed) return json({ error: "sign in first" }, 401, { "set-cookie": `${COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0` });
			answer = await this.send(request, renewed.access, body);
		}
		const out = new Response(answer.body, answer);
		out.headers.delete("www-authenticate");
		if (session.cookie) out.headers.append("set-cookie", session.cookie);
		return out;
	}

	// A file that came by mail, for the owner: the app's session or a sign-in token of its own.
	// recall is asked whose token it is; the file itself is in R2, which only this Worker reads.
	async original(request) {
		if (request.method !== "GET" && request.method !== "HEAD") return json({ error: "only GET" }, 405);
		let token = /^Bearer (.+)$/i.exec(request.headers.get("authorization") ?? "")?.[1];
		let cookie;
		try {
			if (!token) {
				const session = await this.sessions.access(request);
				if (!session) return json({ error: "sign in first" }, 401);
				({ token, cookie } = session);
			}
			if (!(await this.userOf(token))) return json({ error: "sign in first" }, 401);
		} catch (error) {
			if (!(error instanceof Unavailable)) throw error;
			return json({ error: "the sign-in service is not answering; try again in a moment" }, 503, { "retry-after": "10" });
		}
		const key = new URL(request.url).searchParams.get("key");
		const file = this.env.ORIGINALS && isOriginalKey(key) ? await this.env.ORIGINALS.get(key) : null;
		if (!file) return json({ error: "that file is not kept here" }, 404);
		const headers = originalHeaders(
			file.httpMetadata?.contentType ?? "application/octet-stream",
			file.customMetadata?.filename ?? key.split("/").pop(), file.size);
		if (cookie) headers.append("set-cookie", cookie);
		return new Response(request.method === "HEAD" ? null : file.body, { headers });
	}

	// A mail for recall's address, whole. recall says what it kept and hands back the files
	// that came with it, which go to R2 under the keys recall chose. `receiver` names who
	// received the mail and vouches that it is authentic ("agentmail"); without it recall
	// reads the receiving server's own verdict from the message.
	async mail(raw, receiver) {
		await this.ready();
		const headers = { authorization: `Bearer ${await this.ctx.storage.get("internal")}`, "content-type": "message/rfc822" };
		if (receiver) headers["x-mail-verified"] = receiver;
		if (this.env.ORIGINALS) headers["x-mail-keeps-files"] = "1"; // without a bucket recall promises no original
		const answer = await this.ctx.container.getTcpPort(PORT).fetch(`http://container${MAIL_PATH}`, { method: "POST", headers, body: raw });
		const data = await answer.json().catch(() => null);
		if (!answer.ok || !data?.ok) {
			return {
				ok: false, again: answer.status !== 422, // recall's own refusal is final; anything else may pass
				error: data?.error ?? "recall could not save this mail right now; send it again in a few minutes",
			};
		}
		let kept = 0;
		for (const file of this.env.ORIGINALS ? data.originals ?? [] : []) {
			if (!isOriginalKey(file.key)) continue;
			await this.env.ORIGINALS.put(file.key, bytesOf(file.data), {
				httpMetadata: { contentType: file.content_type },
				customMetadata: { filename: file.filename },
			});
			kept++;
		}
		console.log(`mail: saved ${data.saved?.length ?? 0}, kept ${kept} file(s), skipped ${data.skipped?.length ?? 0}`);
		return { ok: true };
	}

	// Forward a request to the container: unchanged, or (for the app) with a session's token
	// in place of the browser's cookie.
	send(request, token, body) {
		const url = new URL(request.url);
		url.protocol = "http:";
		url.host = "container";
		if (token === undefined) {
			const forwarded = new Request(url, request);
			forwarded.headers.delete("host");
			return this.ctx.container.getTcpPort(PORT).fetch(forwarded);
		}
		const headers = new Headers(request.headers);
		for (const name of ["host", "cookie", "content-length"]) headers.delete(name);
		headers.set("authorization", `Bearer ${token}`);
		return this.ctx.container.getTcpPort(PORT).fetch(new Request(url, { method: request.method, headers, body }));
	}

	// Whom recall takes a token to be from: the user id, or null when recall refuses it.
	async userOf(token) {
		await this.ready();
		const answer = await this.ctx.container
			.getTcpPort(PORT)
			.fetch("http://container/api/v1/me", { headers: { authorization: `Bearer ${token}` } });
		if (!answer.ok) return null;
		const { user } = await answer.json();
		return typeof user === "string" && user ? user : null;
	}

	// Runs every few minutes: starts the container if it stopped, and counts as activity.
	async alarm() {
		try {
			await this.ready();
		} catch (error) {
			console.error("keep-alive: the container did not start", error);
		}
		if (this.env.AGENTMAIL_API_KEY && this.env.RECALL_MAIL_INBOX) {
			// The same timer brings in what was mailed to recall's inbox since the last round.
			try {
				const done = await collectMail({
					inbox: String(this.env.RECALL_MAIL_INBOX), key: String(this.env.AGENTMAIL_API_KEY),
					save: (raw) => this.mail(raw, "agentmail"),
				});
				if (done.saved + done.refused + done.waiting) console.log(`mail: ${JSON.stringify(done)}`);
			} catch (error) {
				console.error("mail: the inbox could not be read", error);
			}
		}
		if (this.sessions && Date.now() - this.swept > SWEEP_MS) {
			this.swept = Date.now();
			await this.sessions.sweep().catch((error) => console.error("could not clear ended sessions", error));
		}
		await this.ctx.storage.setAlarm(Date.now() + KEEPALIVE_MS);
	}

	// Concurrent requests share one start; a failed start is retried by the next request.
	ready() {
		this.starting ??= this.startAndWait().finally(() => {
			this.starting = undefined;
		});
		return this.starting;
	}

	async startAndWait() {
		const container = this.ctx.container;
		// A running container keeps the image and settings it started with. deploy.sh sets RELEASE
		// to the deployed commit; a new value replaces the container, which is how a new image or
		// secret takes effect.
		const release = String(this.env.RELEASE ?? "");
		if (container.running && (await this.ctx.storage.get("release")) !== release) {
			await container.destroy("new release");
			for (let i = 0; i < 30 && container.running; i++) {
				await new Promise((resolve) => setTimeout(resolve, 500));
			}
		}
		if (!container.running) {
			// A key only this object and its container know, made anew with each container: it is
			// how recall tells a mail handed over by this Worker from anything else.
			const internal = crypto.randomUUID() + crypto.randomUUID();
			await this.ctx.storage.put("internal", internal);
			const env = { RECALL_ONLINE_HOSTS: "container", RECALL_INTERNAL_KEY: internal };
			for (const name of SETTINGS) {
				if (this.env[name]) env[name] = String(this.env[name]);
			}
			container.start({
				image: container.images.base,
				instance: INSTANCE,
				enableInternet: true, // the database and the embedding service are outside Cloudflare
				env,
			});
			await this.ctx.storage.put("release", release);
		}
		await container.setInactivityTimeout(IDLE_MS);
		if ((await this.ctx.storage.getAlarm()) === null) {
			await this.ctx.storage.setAlarm(Date.now() + KEEPALIVE_MS);
		}
		// Any answer from the health route means the server is listening.
		for (let i = 0; i < START_TRIES; i++) {
			try {
				await container.getTcpPort(PORT).fetch("http://container/healthz");
				return;
			} catch {
				await new Promise((resolve) => setTimeout(resolve, 1000));
			}
		}
		throw new Error("the recall container did not start listening in time");
	}
}

export default {
	fetch(request, env) {
		// What a browser blocked under the app's headers: logged here, without waking the container.
		const path = new URL(request.url).pathname;
		if (path === REPORTS_PATH) return receive(request);
		if (path.startsWith("/internal/")) return json({ error: "not found" }, 404); // the container's own, never the public's
		return env.RECALL.getByName("main").fetch(request);
	},
	// Mail to recall's address (wrangler.jsonc, "addresses").
	email(message, env) {
		return receiveMail(message, (raw) => env.RECALL.getByName("main").mail(raw));
	},
};
