// Mail to recall's address, and the files kept from it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { MAX_MAIL, REFUSED, SAVED, bytesOf, collectMail, isOriginalKey, originalHeaders, receiveMail } from "../src/mail.js";

const mail = (text, size = text.length) => ({
	rawSize: size,
	raw: new Response(text).body,
	rejected: null,
	setReject(reason) {
		this.rejected = reason;
	},
});

test("a mail is handed to recall whole, and recall's refusal goes back to the sender", async () => {
	const seen = [];
	const taken = mail("Subject: hi\r\n\r\nkeep this");
	await receiveMail(taken, async (raw) => (seen.push(new TextDecoder().decode(raw)), { ok: true }));
	assert.deepEqual(seen, ["Subject: hi\r\n\r\nkeep this"]);
	assert.equal(taken.rejected, null);

	const refused = mail("x");
	await receiveMail(refused, async () => ({ ok: false, error: "this address only saves mail from its owner" }));
	assert.equal(refused.rejected, "this address only saves mail from its owner");
});

test("a mail that is too large is refused unread, and a failure asks for another try", async () => {
	const large = mail("x", MAX_MAIL + 1);
	let asked = false;
	await receiveMail(large, async () => (asked = true));
	assert.equal(asked, false);
	assert.match(large.rejected, /up to 10 MB/);

	const unlucky = mail("x");
	await receiveMail(unlucky, async () => {
		throw new Error("the container did not start");
	});
	assert.match(unlucky.rejected, /send it again/);
});

test("only a key recall made for a mailed file names a file", () => {
	assert.equal(isOriginalKey("mail/0123456789abcdef/receipt-2026.pdf"), true);
	for (const key of [null, "", "mail/0123456789abcdef/", "mail/xyz/a.pdf", "other/0123456789abcdef/a.pdf",
		"mail/0123456789abcdef/../../secret", "mail/0123456789abcdef/a b.pdf", "mail/0123456789abcdef/a/b.pdf"]) {
		assert.equal(isOriginalKey(key), false, String(key));
	}
});

test("a PDF or picture is shown in place; anything else is a download and never runs", () => {
	const pdf = originalHeaders("application/pdf", "Lease 2026.pdf", 1200);
	assert.equal(pdf.get("content-type"), "application/pdf");
	assert.equal(pdf.get("content-disposition"), "inline; filename*=UTF-8''Lease%202026.pdf");
	assert.equal(pdf.get("content-length"), "1200");
	assert.equal(pdf.get("x-content-type-options"), "nosniff");

	const page = originalHeaders("text/html", "page.html");
	assert.equal(page.get("content-type"), "application/octet-stream");
	assert.match(page.get("content-disposition"), /^attachment;/);
	assert.match(page.get("content-security-policy"), /sandbox/);
	assert.equal(originalHeaders("image/svg+xml", "a.svg").get("content-type"), "application/octet-stream");
	assert.equal(originalHeaders("image/png", "a.png").get("content-disposition").startsWith("inline"), true);
});

test("a file comes back from recall as base64", () => {
	assert.deepEqual([...bytesOf("JVBERi0x")], [...new TextEncoder().encode("%PDF-1")]);
});

// A stand-in for AgentMail: the inbox's unread mail, the raw message of each, and the labels set.
function agentmail(messages, { listStatus = 200 } = {}) {
	const calls = [];
	const labels = {};
	const fetch = async (url, init = {}) => {
		calls.push([init.method ?? "GET", String(url), init.headers?.authorization]);
		const path = String(url);
		if (path.startsWith("https://files.example/")) {
			const found = messages.find((m) => path.endsWith(m.file));
			return found?.body === undefined ? new Response("gone", { status: 403 }) : new Response(found.body);
		}
		if (path.includes("/messages?")) return Response.json({ messages: messages.map((m) => ({ message_id: m.id })) }, { status: listStatus });
		const found = messages.find((m) => path.includes(encodeURIComponent(m.id)));
		if (init.method === "PATCH") {
			labels[found.id] = JSON.parse(init.body);
			return Response.json({});
		}
		return Response.json({ message_id: found.id, size: found.size ?? 10, download_url: `https://files.example/${found.file}` });
	};
	return { fetch, calls, labels };
}

test("unread mail in the inbox is handed to recall and labelled with what became of it", async () => {
	const inbox = agentmail([
		{ id: "<a@mail>", file: "a.eml", body: "From: me\r\n\r\nkeep" },
		{ id: "<b@mail>", file: "b.eml", body: "From: someone\r\n\r\nspam" },
		{ id: "<c@mail>", file: "c.eml", body: "x", size: MAX_MAIL + 1 },
	]);
	const seen = [];
	const done = await collectMail({
		inbox: "keep@inbox.example", key: "k", fetch: inbox.fetch,
		save: async (raw) => {
			const text = new TextDecoder().decode(raw);
			seen.push(text);
			return text.includes("spam") ? { ok: false, error: "this address only saves mail from its owner" } : { ok: true };
		},
	});
	assert.deepEqual(done, { saved: 1, refused: 2, waiting: 0 });
	assert.deepEqual(seen, ["From: me\r\n\r\nkeep", "From: someone\r\n\r\nspam"]); // the large one is never fetched
	assert.deepEqual(inbox.labels["<a@mail>"], { add_labels: [SAVED], remove_labels: ["unread"] });
	assert.deepEqual(inbox.labels["<b@mail>"], { add_labels: [REFUSED], remove_labels: ["unread"] });
	assert.deepEqual(inbox.labels["<c@mail>"], { add_labels: [REFUSED], remove_labels: ["unread"] });
	const [method, url, auth] = inbox.calls[0];
	assert.equal(method, "GET");
	assert.equal(url, "https://api.agentmail.to/v0/inboxes/keep%40inbox.example/messages?labels=unread&labels=received&ascending=true&limit=5");
	assert.equal(auth, "Bearer k");
	assert.equal(inbox.calls.find(([, u]) => u.startsWith("https://files.example/"))[2], undefined); // the key stays with AgentMail
});

test("a mail recall could not take just now stays unread for the next round", async () => {
	const inbox = agentmail([{ id: "<a@mail>", file: "a.eml", body: "x" }, { id: "<b@mail>", file: "b.eml" }]);
	const done = await collectMail({
		inbox: "keep@inbox.example", key: "k", fetch: inbox.fetch,
		save: async () => ({ ok: false, again: true, error: "recall could not save this mail right now" }),
	});
	assert.deepEqual(done, { saved: 0, refused: 0, waiting: 2 });
	assert.deepEqual(inbox.labels, {});
	await assert.rejects(collectMail({ inbox: "i", key: "k", fetch: agentmail([], { listStatus: 401 }).fetch, save: async () => ({ ok: true }) }), /401/);
});
