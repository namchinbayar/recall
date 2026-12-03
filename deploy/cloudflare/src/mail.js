// Mail to recall's own address, and the files that came with it.
//
// A mail reaches the Worker one of two ways. The address is an AgentMail inbox: every few
// minutes the Worker asks AgentMail what is unread there (collectMail). Or the address is on a
// zone whose mail Cloudflare handles: Email Routing calls the Worker's email handler
// (receiveMail). Either way the whole message goes to recall in the container, and the
// attachments recall names are kept in R2 so the apps can open them again. recall decides what
// a mail is and whether its sender may save (src/recall/mail.py). Nothing here trusts a header
// of the mail.

export const MAX_MAIL = 10_000_000; // bytes of one message; more is refused before it is read
export const MAIL_PATH = "/internal/mail"; // on the container only; never answered from outside
export const ORIGINAL_PATH = "/api/v1/original";

// A key recall made for a mailed file: mail/<16 hex of its content>/<its name, made safe>.
const KEY = /^mail\/[0-9a-f]{16}\/[A-Za-z0-9._-]{1,150}$/;
export const isOriginalKey = (key) => typeof key === "string" && KEY.test(key) && !key.includes("..");

// Kinds a browser may show in place. Anything else is handed over as a download, so a mailed
// page or drawing can never run in the app's own address.
const SHOWN = new Set(["application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"]);

export function originalHeaders(type, name, size) {
	const shown = SHOWN.has(type);
	const headers = new Headers({
		"content-type": shown ? type : "application/octet-stream",
		"content-disposition": `${shown ? "inline" : "attachment"}; filename*=UTF-8''${encodeURIComponent(name)}`,
		"x-content-type-options": "nosniff",
		"cache-control": "private, no-store",
		"referrer-policy": "no-referrer",
	});
	if (type !== "application/pdf") headers.set("content-security-policy", "default-src 'none'; sandbox");
	if (Number.isFinite(size)) headers.set("content-length", String(size));
	return headers;
}

export function bytesOf(base64) {
	const text = atob(base64);
	const bytes = new Uint8Array(text.length);
	for (let i = 0; i < text.length; i++) bytes[i] = text.charCodeAt(i);
	return bytes;
}

// The email handler. `save` hands the message to recall and answers { ok, error }.
export async function receiveMail(message, save) {
	if (message.rawSize > MAX_MAIL) {
		message.setReject("recall keeps mail up to 10 MB; this one is larger");
		return;
	}
	let answer;
	try {
		answer = await save(await new Response(message.raw).arrayBuffer());
	} catch (error) {
		console.error("mail: recall did not answer", error);
		answer = { ok: false, error: "recall could not save this mail right now; send it again in a few minutes" };
	}
	if (!answer.ok) message.setReject(String(answer.error || "not saved").slice(0, 300));
}

// ----- AgentMail ---------------------------------------------------------------------------
// The inbox is read with an API key; nothing of AgentMail's calls in here. AgentMail leaves mail
// it could not authenticate, spam and blocked senders out of what it lists, so what is listed
// really came from its From address. A handled mail loses `unread` and gains a label saying
// what became of it, which is also where to look when a mail did not turn up in recall.

const AGENTMAIL = "https://api.agentmail.to/v0";
export const SAVED = "recall-saved";
export const REFUSED = "recall-refused";
const AT_ONCE = 5; // mails taken in one round; the rest wait for the next

// `save` hands one raw message to recall and answers { ok, error, again }.
export async function collectMail({ inbox, key, save, fetch = globalThis.fetch }) {
	const api = (path, init = {}) =>
		fetch(`${AGENTMAIL}/inboxes/${encodeURIComponent(inbox)}${path}`, {
			...init,
			headers: { authorization: `Bearer ${key}`, ...(init.body ? { "content-type": "application/json" } : {}) },
		});
	const listed = await api(`/messages?labels=unread&labels=received&ascending=true&limit=${AT_ONCE}`);
	if (!listed.ok) throw new Error(`AgentMail answered ${listed.status} to the list`);
	const { messages = [] } = await listed.json();
	const done = { saved: 0, refused: 0, waiting: 0 };
	for (const message of messages) {
		const id = encodeURIComponent(message.message_id);
		let outcome;
		try {
			const where = await api(`/messages/${id}/raw`);
			if (!where.ok) throw new Error(`AgentMail answered ${where.status} for the message`);
			const { download_url: url, size } = await where.json();
			if (size > MAX_MAIL) {
				outcome = { ok: false, error: "larger than 10 MB" };
			} else {
				if (!String(url).startsWith("https://")) throw new Error("no address to fetch the message from");
				const raw = await fetch(url);
				if (!raw.ok) throw new Error(`the message could not be fetched (${raw.status})`);
				outcome = await save(await raw.arrayBuffer());
			}
		} catch (error) {
			console.error("mail: left for the next round", error);
			outcome = { ok: false, again: true };
		}
		if (!outcome.ok && outcome.again) {
			done.waiting++;
			continue;
		}
		if (!outcome.ok) console.log(`mail: refused (${outcome.error})`);
		const marked = await api(`/messages/${id}`, {
			method: "PATCH",
			body: JSON.stringify({ add_labels: [outcome.ok ? SAVED : REFUSED], remove_labels: ["unread"] }),
		});
		if (!marked.ok) console.error(`mail: could not label a handled message (${marked.status}); it will be read again`);
		done[outcome.ok ? "saved" : "refused"]++;
	}
	return done;
}
