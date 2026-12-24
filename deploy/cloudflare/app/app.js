// The recall app: search, save and look after what recall knows, from a phone or a desktop.
//
// Plain JavaScript, no build step. The pages talk to recall's web API under /api/v1 and never
// see a token: the Worker that serves these files signs the user in and keeps the tokens, and
// the browser only holds a session cookie it cannot read. Everything recall returns is put on
// the page as text, never as HTML.

const API = "/api/v1";
const DRAFT = "recall-draft"; // what was being saved when the sign-in ran out
const main = document.getElementById("main");

const KINDS = {
	memory: ["Memory", "memories"], learned: ["Learned", "learned"], session: ["Session", "sessions"],
	note: ["Note", "notes"], page: ["Page", "pages"], file: ["File", "files"],
	chat: ["Chat", "chats"], digest: ["Digest", "digests"], notification: ["Alert", "alerts"],
};
const kindOf = (kind) => (kind in KINDS ? kind : "file");
const kindName = (kind) => KINDS[kindOf(kind)][0];
const kindPlural = (kind) => KINDS[kindOf(kind)][1];
/** "1 file", "59 files" */
const kindCount = (kind, total) => `${count(total)} ${total === 1 ? kindName(kind).toLowerCase() : kindPlural(kind)}`;

// ----- small helpers ---------------------------------------------------------

/** Make an element. Text children are added as text, so nothing from recall is parsed as HTML. */
function el(tag, props, ...kids) {
	const node = document.createElement(tag);
	for (const [name, value] of Object.entries(props ?? {})) {
		if (value == null || value === false) continue;
		if (name === "class") node.className = value;
		else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
		else node.setAttribute(name, value === true ? "" : String(value));
	}
	node.append(...kids.flat().filter((kid) => kid != null && kid !== false));
	return node;
}

const count = (value) => new Intl.NumberFormat().format(value ?? 0);
const plural = (value, one, many = `${one}s`) => `${count(value)} ${value === 1 ? one : many}`;

/** recall's times are UTC; some arrive without saying so. */
function dateOf(iso) {
	if (!iso) return null;
	const date = new Date(/(?:[zZ]|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
	return Number.isNaN(date.getTime()) ? null : date;
}

function day(iso) {
	const date = dateOf(iso);
	if (!date) return "";
	const sameYear = date.getFullYear() === new Date().getFullYear();
	return date.toLocaleDateString(undefined, { month: "short", day: "numeric", ...(sameYear ? {} : { year: "numeric" }) });
}

function clock(iso) {
	const date = dateOf(iso);
	return date ? date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hour12: false }) : "";
}

function dayHeading(date) {
	const start = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
	const days = Math.round((start(new Date()) - start(date)) / 86_400_000);
	const full = date.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
	return days === 0 ? `Today · ${full}` : days === 1 ? `Yesterday · ${full}` : full;
}

// ----- messages ---------------------------------------------------------------
// A message about what just happened. Each one is its own manual popover: it sits above
// everything else and leaves only when it is closed. A confirmation is closed after a few
// seconds, because the page already shows what changed. An error stays until it is dismissed,
// so a failed action cannot go by unnoticed.

const toasts = document.getElementById("toasts");
const POPOVER = Object.hasOwn(HTMLElement.prototype, "popover"); // without it a message is a fixed box
const STAY_MS = 4000;
let toastCount = 0;

/** Say it to a screen reader: ariaNotify where the browser has it, else the page's live region. */
function announce(message, urgent) {
	if (typeof document.ariaNotify === "function") return document.ariaNotify(message, { priority: urgent ? "high" : "normal" });
	const region = document.getElementById("announce");
	document.getElementById("announce-label").hidden = false;
	region.textContent = "";
	requestAnimationFrame(() => { region.textContent = message; });
}

/** Lift each message above the ones under it. */
function stackToasts() {
	let lift = 0;
	for (const box of [...toasts.children].reverse()) {
		if ("closing" in box.dataset) continue; // fading out: the others take its place
		box.style.setProperty("--lift", `${lift}px`);
		lift += box.offsetHeight + 8;
	}
}

function toast(message, { error = false } = {}) {
	// Under the confirm dialog a message could be neither seen nor reached: show it once that closes.
	if (dialog.open) return dialog.addEventListener("close", () => toast(message, { error }), { once: true });
	if (!error) for (const old of toasts.querySelectorAll(".toast:not(.error)")) old.dispatchEvent(new Event("leave"));

	const id = `toast-${++toastCount}`;
	const from = document.activeElement; // where the focus was, to give it back
	const close = el("button", {
		class: "toast-close", type: "button", "aria-label": "Dismiss",
		...(POPOVER ? { popovertarget: id, popovertargetaction: "hide" } : {}),
	}, icon("M6 6l12 12M18 6L6 18", 16, 2));
	const box = el("div", { id, class: error ? "toast error" : "toast", ...(POPOVER ? { popover: "manual" } : {}) },
		el("p", {}, message), close);
	let timer;
	let hadFocus = false;

	const gone = () => {
		if (!box.isConnected) return;
		clearTimeout(timer);
		const next = box.previousElementSibling ?? box.nextElementSibling;
		box.remove();
		stackToasts();
		// Dismissed with the focus on it: on to the next message, or back to where the focus was.
		if (hadFocus) (next?.querySelector("button") ?? (from?.isConnected ? from : main)).focus({ preventScroll: true });
	};
	// Fade out (app.css), then close. The Dismiss button closes at once: the browser hides a popover
	// for its own button without asking.
	const leave = async () => {
		if (!box.isConnected || "closing" in box.dataset) return;
		box.dataset.closing = "";
		stackToasts();
		await Promise.race([
			Promise.allSettled(box.getAnimations().map((fade) => fade.finished)),
			new Promise((resolve) => setTimeout(resolve, 500)), // a hidden tab never finishes a fade
		]);
		if (!box.isConnected) return;
		hadFocus = box.contains(document.activeElement);
		if (POPOVER && box.matches(":popover-open")) box.hidePopover(); // its toggle event calls gone()
		else gone();
	};
	box.addEventListener("beforetoggle", (event) => { if (event.newState === "closed") hadFocus = box.contains(document.activeElement); });
	box.addEventListener("toggle", (event) => { if (event.newState === "closed") gone(); });
	box.addEventListener("leave", leave);
	if (!POPOVER) close.addEventListener("click", leave);

	toasts.append(box);
	if (POPOVER) box.showPopover();
	stackToasts();
	announce(message, error);
	if (!error) {
		// Not while it is being read or reached for: wait until the pointer and the focus have left it.
		const expire = () => {
			if (box.contains(document.activeElement) || box.matches(":hover")) timer = setTimeout(expire, 1000);
			else leave();
		};
		timer = setTimeout(expire, STAY_MS);
	}
}

/** Mark a button busy without disabling it, so it keeps the focus. Returns false when it already is. */
function busy(button, on) {
	if (on && button.getAttribute("aria-disabled") === "true") return false;
	if (on) button.setAttribute("aria-disabled", "true");
	else button.removeAttribute("aria-disabled");
	return true;
}

const wait = () => el("div", { class: "wait", "aria-hidden": "true" });

/** Bold and code marks inside one line of saved text. */
function inline(text) {
	return text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/).filter(Boolean).map((part) => {
		if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) return el("strong", {}, part.slice(2, -2));
		if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) return el("code", {}, part.slice(1, -1));
		return part;
	});
}

/** Saved text is mostly Markdown. Show its headings, lists and code as such, built node by
 *  node from the text, so nothing in it is ever run or parsed as HTML. */
function rich(text) {
	const out = el("div", { class: "text" });
	let list = null;
	let code = null;
	let lines = [];
	const flush = () => {
		if (lines.length) out.append(el("p", {}, inline(lines.join("\n"))));
		lines = [];
	};
	for (const line of String(text ?? "").split("\n")) {
		const fence = /^\s*```/.test(line);
		if (code) {
			if (fence) {
				out.append(el("pre", {}, code.join("\n")));
				code = null;
			} else code.push(line);
			continue;
		}
		const heading = /^(#{1,4})\s+(.+)$/.exec(line);
		const bullet = /^\s*[-*•]\s+(.+)$/.exec(line);
		if (fence || heading || bullet || !line.trim()) flush();
		if (!bullet) list = null;
		if (fence) code = [];
		else if (heading) out.append(el(heading[1].length < 3 ? "h2" : "h3", {}, inline(heading[2])));
		else if (bullet) {
			if (!list) out.append((list = el("ul", {})));
			list.append(el("li", {}, inline(bullet[1])));
		} else if (line.trim()) lines.push(line);
	}
	if (code) out.append(el("pre", {}, code.join("\n")));
	flush();
	return out;
}

/** The same text without its marks, for a short preview. */
const plain = (text) => String(text ?? "").replace(/\*\*|`/g, "").replace(/^\s*#{1,4}\s+/gm, "");

// ----- talking to recall -----------------------------------------------------

class SignedOut extends Error {}

async function api(path, { method = "GET", body } = {}) {
	let answer;
	try {
		answer = await fetch(API + path, {
			method,
			headers: { "X-Recall-App": "1", ...(body ? { "Content-Type": "application/json" } : {}) },
			body: body ? JSON.stringify(body) : undefined,
		});
	} catch {
		throw new Error(navigator.onLine === false ? "You are offline." : "recall could not be reached.");
	}
	if (answer.status === 401) {
		signIn();
		throw new SignedOut();
	}
	const data = await answer.json().catch(() => null);
	if (!answer.ok) throw new Error(data?.error || `recall answered with an error (${answer.status}).`);
	return data ?? {};
}

/** Whose recall this is: "owner", or "member" for an account the owner added, which has memories,
 *  notes and search but not the owner's timeline, open items or profile. Asked once. */
let roleAsked;
function role() {
	roleAsked ??= api("/me").then((me) => {
		const kind = me.role === "member" ? "member" : "owner";
		document.body.classList.toggle("member", kind === "member");
		return kind;
	}).catch((error) => {
		roleAsked = undefined;
		throw error;
	});
	return roleAsked;
}

function signIn() {
	turn++; // whatever was loading is no longer wanted
	document.body.classList.add("signed-out");
	document.title = "Sign in · recall";
	const next = location.pathname + location.search;
	showKeep(false);
	main.replaceChildren(
		win({ name: "sign in", tone: "gold", heading: "h1", cls: "signin" },
			el("p", { class: "said" }, "Sign in to open recall"),
			el("p", { class: "muted" }, "Your knowledge base is private. Sign in to search it and save to it."),
			el("a", { class: "button primary", href: `/auth/login?next=${encodeURIComponent(next)}` }, "Sign in"),
		),
	);
}

async function signOut(event) {
	const button = event.currentTarget;
	if (!busy(button, true)) return;
	try {
		await fetch("/auth/logout", { method: "POST", headers: { "X-Recall-App": "1" } });
		signIn();
	} catch {
		toast("Could not sign out: recall could not be reached.", { error: true });
		busy(button, false);
	}
}

// ----- confirm before removing something -------------------------------------

const dialog = document.getElementById("confirm");

function ask({ title, text, yes }) {
	dialog.querySelector("#confirm-title").textContent = title;
	dialog.querySelector("#confirm-text").textContent = text;
	dialog.querySelector("#confirm-yes").textContent = yes;
	dialog.returnValue = "";
	dialog.showModal();
	return new Promise((resolve) => {
		dialog.addEventListener("close", () => {
			const answer = dialog.returnValue;
			dialog.returnValue = ""; // Esc sets none, and a stale one must not count as a yes
			resolve(answer === "yes");
		}, { once: true });
	});
}

// Tapping outside closes the dialog where the browser does not do that itself (closedby).
if (!("closedBy" in HTMLDialogElement.prototype)) {
	const outside = (event) => {
		const box = dialog.getBoundingClientRect();
		return event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom;
	};
	let pressedOutside = false;
	dialog.addEventListener("pointerdown", (event) => { pressedOutside = outside(event); });
	dialog.addEventListener("pointerup", (event) => { if (pressedOutside && outside(event)) dialog.close(); });
}

async function forget(memory, after) {
	const short = memory.text.length > 140 ? `${memory.text.slice(0, 140)}…` : memory.text;
	if (!(await ask({ title: "Forget this memory?", text: `“${short}” will be removed for good.`, yes: "Forget" }))) return;
	try {
		await api(`/memories/${encodeURIComponent(memory.id)}`, { method: "DELETE" });
		toast("Forgotten");
		after();
	} catch (error) {
		if (!(error instanceof SignedOut)) toast(error.message, { error: true });
	}
}

/** Helped / Misled under a search hit: later searches lean on that source a little more or less. */
function rateButtons(hit, q) {
	const row = el("div", { class: "row-actions" });
	const rate = async (helpful) => {
		for (const button of row.querySelectorAll("button")) button.disabled = true;
		try {
			await api("/feedback", { method: "POST", body: { source: hit.source, helpful, query: q } });
			row.replaceChildren(el("span", { class: "small muted" }, helpful ? "Marked helpful" : "Marked misleading"));
		} catch (error) {
			for (const button of row.querySelectorAll("button")) button.disabled = false;
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		}
	};
	row.append(
		el("button", { class: "button quiet", type: "button", onclick: () => rate(true) }, "Helped"),
		el("button", { class: "button quiet", type: "button", onclick: () => rate(false) }, "Misled"));
	return row;
}

async function restore(memory, after) {
	try {
		await api(`/retired/${encodeURIComponent(memory.id)}/restore`, { method: "POST" });
		toast("Restored");
		after();
	} catch (error) {
		if (!(error instanceof SignedOut)) toast(error.message, { error: true });
	}
}

// ----- shared pieces ---------------------------------------------------------

const itemHref = (source) => `/item?${new URLSearchParams({ id: source })}`;

function chips(current, choices, href, label = "Show") {
	return el("nav", { class: "chips", "aria-label": label },
		choices.map(([value, name, total]) =>
			el("a", { href: href(value), "data-chip": value, "aria-current": value === current ? "true" : null },
				name, total == null ? null : el("span", { class: "count" }, count(total)))),
	);
}

function problem(error) {
	return el("div", { class: "notice", "data-error": true },
		el("p", {}, el("strong", {}, error.message)),
		el("button", { class: "button", type: "button", onclick: () => show() }, "Try again"),
	);
}

const empty = (text) => el("div", { class: "notice" }, el("p", {}, text));

/** A titled window: the kind's colour, its name, and at the right of the title bar what there is
 *  to count (text or nodes). `href` makes the name a link to the window's own page. */
function win({ name, tone = "blue", count: tally, href, heading = "h2", cls = "" }, ...body) {
	return el("section", { class: `win tone-${tone} ${cls}`.trim() },
		el("div", { class: "tb" },
			el(heading, { class: "tb-name" }, href ? el("a", { href }, name) : name),
			el("span", { class: "tb-fill", "aria-hidden": "true" }),
			tally == null || tally === "" ? null : el("span", { class: "tb-count" }, tally)),
		el("div", { class: "win-body" }, ...body));
}

/** A page of the app is one window, and its name is the page's heading. */
const page = (name, tone, tally, ...body) => win({ name, tone, count: tally, heading: "h1", cls: "page" }, ...body);

const TONES = { memory: "gold", learned: "gold", chat: "gold", session: "violet", digest: "violet" };
const toneOf = (kind) => TONES[kindOf(kind)] ?? "blue";

function memoryRow(memory, after) {
	const retired = memory.retired;
	const tags = (memory.tags ?? []).filter((tag) => tag !== "learned");
	return el("div", { class: "row" },
		el("div", { class: "row-meta" },
			el("span", { class: `label kind-${kindOf(memory.kind)}` },
				[memory.kind === "learned" ? "Learned from a chat" : "Memory", day(memory.at)].filter(Boolean).join(" · ")),
		),
		el("p", {}, memory.text),
		retired ? el("p", { class: "small muted" },
			[`Retired ${day(retired.at)}`.trim(), retired.why].filter(Boolean).join(": ")) : null,
		!retired && memory.replaces ? el("p", { class: "small muted" }, "Corrects an earlier memory, kept under Retired") : null,
		tags.length ? el("div", { class: "tags" }, tags.map((tag) => el("span", {}, tag))) : null,
		el("div", { class: "row-actions" }, retired
			? el("button", { class: "button quiet", type: "button", onclick: () => restore(memory, after) }, "Restore")
			: el("button", { class: "button quiet", type: "button", onclick: () => forget(memory, after) }, "Forget")),
	);
}

// ----- keep: the window that drops from the bar ---------------------------------
// Saving a fact or a note is one press away on every page. The window is a popover: it sits above
// the page without closing it off, so a message about what happened can still be seen and dismissed.

const PLACEHOLDERS = {
	memory: "A fact to remember",
	note: "Text to find later",
};
const keepBox = document.getElementById("keep");
const keepForm = document.getElementById("keep-form");
const keepText = document.getElementById("save-text");

function showKeep(on) {
	if (POPOVER) {
		if (keepBox.matches(":popover-open") !== on) keepBox.togglePopover(on);
	} else keepBox.classList.toggle("shown", on);
	if (on) keepText.focus();
}

{
	const submit = keepForm.querySelector("[type=submit]");
	const chosen = () => new FormData(keepForm).get("as");
	keepForm.addEventListener("change", () => { keepText.placeholder = PLACEHOLDERS[chosen()]; });
	keepText.addEventListener("keydown", (event) => {
		if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.isComposing) {
			event.preventDefault();
			keepForm.requestSubmit();
		}
	});
	keepForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		const value = keepText.value.trim();
		const as = chosen();
		if (!value) return keepText.focus();
		if (as === "memory" && value.length > 2000) return toast("A memory holds up to 2,000 characters. Save this as a note.", { error: true });
		if (!busy(submit, true)) return;
		try {
			if (as === "memory") await api("/memories", { method: "POST", body: { fact: value } });
			else await api("/notes", { method: "POST", body: { text: value } });
			keepText.value = "";
			showKeep(false);
			toast(as === "memory" ? "Saved as a memory" : "Saved as a note");
			if (["/", "/memories", "/sources"].includes(location.pathname)) show(); // the page counts or lists what was just kept
		} catch (error) {
			if (error instanceof SignedOut) sessionStorage.setItem(DRAFT, value);
			else toast(error.message, { error: true });
		} finally {
			busy(submit, false);
		}
	});
	if (!POPOVER) { // no popover: the two buttons open and shut it themselves
		document.getElementById("keep-open").addEventListener("click", () => showKeep(!keepBox.classList.contains("shown")));
		keepBox.querySelector(".tb-close").addEventListener("click", () => showKeep(false));
	}
}

/** What was being kept when the sign-in ran out comes back, in the window it was typed in. */
function offerDraft() {
	const draft = sessionStorage.getItem(DRAFT);
	if (!draft || document.body.classList.contains("signed-out")) return;
	sessionStorage.removeItem(DRAFT);
	keepText.value = draft;
	showKeep(true);
}

// ----- home: the desk ----------------------------------------------------------
// One window has the floor: ask. Beside it, what is open and what came in today. Along the foot
// of the desk runs the tide.

/** The search field: it opens the Search page with the words typed. */
function searchBox() {
	const input = el("input", {
		type: "search", id: "home-q", name: "q", maxlength: "1000", placeholder: "Ask or search everything you saved",
		autocomplete: "off", autocapitalize: "off", spellcheck: "false", enterkeyhint: "search",
	});
	return el("form", {
		class: "search-form home-search", role: "search",
		onsubmit: (event) => {
			event.preventDefault();
			const q = input.value.trim();
			navigate(q ? `/search?${new URLSearchParams({ q })}` : "/search");
		},
	},
	el("label", { class: "sr", for: "home-q" }, "Search recall"),
	input,
	el("button", { type: "submit", "aria-label": "Find" }, arrow()));
}

const TIDE = " .·:-=+*#";

/** Rows of characters whose height follows two slow waves. Decoration: hidden from screen readers,
 *  still under reduced motion, and not drawn while the browser is not rendering it. */
function tide(rows = 7) {
	const pre = el("pre", {});
	const box = el("div", { class: "tide", "aria-hidden": "true" }, pre);
	let t = Math.random() * 20;
	let rendered = true;
	let timer;
	const draw = () => {
		const cols = Math.ceil(box.clientWidth / 6.2) + 1;
		if (cols < 3) return;
		let out = "";
		for (let r = 0; r < rows; r++) {
			for (let c = 0; c < cols; c++) {
				const height = 0.5 + 0.28 * Math.sin(c / 9 + t) + 0.18 * Math.sin(c / 3.7 - t * 1.6);
				const depth = (r + 1) / rows - (1 - height);
				out += depth <= 0 ? " " : TIDE[Math.min(TIDE.length - 1, 1 + Math.floor(depth * (TIDE.length - 1) * 1.2))];
			}
			out += "\n";
		}
		pre.textContent = out;
	};
	box.addEventListener("contentvisibilityautostatechange", (event) => { rendered = !event.skipped; });
	if (!("contentVisibility" in document.documentElement.style) && "IntersectionObserver" in window) {
		new IntersectionObserver(([entry]) => { rendered = entry.isIntersecting; }, { rootMargin: "200px" }).observe(box);
	}
	if ("ResizeObserver" in window) new ResizeObserver(draw).observe(box);
	else requestAnimationFrame(draw);
	if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
		timer = setInterval(() => {
			if (!box.isConnected) return clearInterval(timer); // the desk was left
			if (rendered && !document.hidden) {
				t += 0.06;
				draw();
			}
		}, 140);
	}
	return box;
}

async function home({ paint, live }) {
	document.title = "recall";
	const find = searchBox();
	const sea = tide();
	const foot = el("div", { class: "foot desk-foot" },
		el("button", { class: "button quiet", type: "button", onclick: signOut }, "Sign out"));
	const ask = (...body) => win({ name: "ask", tone: "gold", cls: "ask" }, find, ...body);
	/** Paint, and leave the cursor in the search field when it was there. */
	const lay = (...nodes) => {
		const typing = find.contains(document.activeElement);
		paint(el("h1", { class: "sr" }, "Home"), ...nodes);
		if (typing && live()) find.querySelector("input").focus({ preventScroll: true });
	};
	const load = async () => {
		try {
			if ((await role()) === "member") {
				const [status, sources, learned] = await Promise.all([
					api("/status"), api("/sources?limit=1"), api("/memories?learned=1&limit=2")]);
				lay(el("div", { class: "desk" }, askWindow(find, status, sources, learned.memories ?? [], load, true)), sea, foot);
				return;
			}
			const [status, sources, learned, counts, events, open] = await Promise.all([
				api("/status"), api("/sources?limit=1"), api("/memories?learned=1&limit=2"),
				api("/events/counts?since=24h"), api("/events?since=24h&limit=40"), api("/open?days=14"),
			]);
			lay(el("div", { class: "desk" },
				askWindow(find, status, sources, learned.memories ?? [], load),
				openWindow(open), dayWindow(counts, events.events ?? [])), sea, foot);
		} catch (error) {
			if (!(error instanceof SignedOut) && live()) lay(el("div", { class: "desk" }, ask()), problem(error), foot);
		}
	};
	lay(el("div", { class: "desk" }, ask(wait()), wait(), wait()), sea);
	await load();
}

function askWindow(find, status, sources, learned, reload, member = false) {
	const waiting = status.unread_turns ?? 0;
	const profileLine = [
		status.profile_written ? `Profile updated ${day(status.profile_written)}` : "No profile yet",
		waiting ? `${plural(waiting, "exchange")} waiting` : "nothing waiting",
	].join(", ");
	const short = (text) => (text.length > 60 ? `${text.slice(0, 60)}…` : text);
	return win({
		name: "ask", tone: "gold", cls: "ask",
		count: [
			el("a", { href: "/memories" }, plural(status.memories ?? 0, "memory", "memories")), ", ",
			el("a", { href: "/sources" }, plural(sources.total ?? 0, "source")),
		],
	},
	find,
	el("a", { class: "meta", href: "/memories?show=learned" },
		status.learned ? `Learned lately, ${count(learned.length)} of ${count(status.learned)}` : "Learned lately"),
	learned.length
		? el("ul", { class: "facts" }, learned.map((memory) => el("li", { class: "fact" },
			el("div", {},
				el("p", { class: "said big" }, memory.text),
				el("p", { class: "meta" }, [day(memory.at), "from a chat"].filter(Boolean).join(", "))),
			el("button", {
				class: "forget", type: "button", "aria-label": `Forget: ${short(memory.text)}`,
				onclick: () => forget(memory, reload),
			}, icon("M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 12.5h9l1-12.5", 18, 1.8)))))
		: el("p", { class: "small muted" }, "Nothing learned from your chats yet."),
	member ? null : el("a", { class: "meta", href: "/profile" }, profileLine));
}

/** What is open, your own steps first: three of them, each with its Done. The rest is on the Open page. */
function openWindow(open) {
	const items = (open.notes ?? []).flatMap((note) => note.items ?? []);
	const mine = items.filter((item) => item.kind === "step");
	let left = mine.length ? mine.length : (open.total ?? items.length);
	const number = el("span", {}, count(left));
	const changed = (by) => {
		left += by;
		number.textContent = count(left);
	};
	return win({ name: mine.length || !items.length ? "open, yours" : "open", tone: "violet", href: "/open", count: number },
		items.length
			? el("ul", { class: "open-list", role: "list" }, (mine.length ? mine : items).slice(0, 3).map((item) => openRow(item, changed, false)))
			: el("p", { class: "small muted" }, `Nothing is open from the last ${open.days ?? 14} days.`));
}

/** The last day. Chats and digests are what is worth a look; alerts come in by the hundred, so
 *  they only take what room is left. */
function dayWindow(counts, events) {
	const kinds = counts.kinds ?? {};
	const said = [["chat", "chat"], ["digest", "digest"], ["notification", "alert"]]
		.filter(([kind]) => kinds[kind]).map(([kind, one]) => plural(kinds[kind], one)).join(", ");
	const alert = (event) => kindOf(event.kind) === "notification";
	const rows = [...events.filter((event) => !alert(event)), ...events.filter(alert)].slice(0, 4)
		.sort((a, b) => (dateOf(b.at) ?? 0) - (dateOf(a.at) ?? 0));
	return win({ name: "last 24 hours", tone: "blue", href: "/timeline", count: said },
		rows.length
			? el("ul", { class: "lines" }, rows.map((event) => el("li", { class: "line" },
				el("time", {}, clock(event.at)),
				el("span", { class: `label kind-${kindOf(event.kind)}` }, kindName(event.kind)),
				el("span", { class: "clamp-1" }, event.title || "Untitled"))))
			: el("p", { class: "small muted" }, "Nothing came in during this time."));
}

// ----- search ----------------------------------------------------------------

async function search({ params, paint, live }) {
	const q = (params.get("q") ?? "").trim();
	const events = params.get("events") === "1";
	document.title = q ? `${q} · recall` : "Search · recall";

	const input = el("input", {
		type: "search", id: "q", name: "q", value: q, maxlength: "1000", placeholder: "Ask or search everything you saved",
		autocomplete: "off", autocapitalize: "off", spellcheck: "false", enterkeyhint: "search",
	});
	const box = el("input", { type: "checkbox", name: "events", checked: events });
	const go = () => {
		const next = new URLSearchParams();
		if (input.value.trim()) next.set("q", input.value.trim());
		if (box.checked) next.set("events", "1");
		navigate(`/search${next.size ? `?${next}` : ""}`);
	};
	box.addEventListener("change", go);
	const results = el("div", {});

	const suggestions = el("div", { "aria-live": "polite" });
	paint(page("search", "blue", null,
		el("form", { class: "search-form", role: "search", onsubmit: (event) => { event.preventDefault(); go(); } },
			el("label", { class: "sr", for: "q" }, "Search recall"),
			input,
			el("button", { type: "submit", "aria-label": "Find" }, arrow())),
		el("label", { class: "check" }, box, "Include alerts and chats"),
		suggestions,
		results));
	asYouType(input, suggestions, results, q, events, live, go);
	if (!q) return input.focus();

	results.replaceChildren(wait());
	try {
		// In the body, not the address: what is searched for stays out of the request logs.
		const { hits = [] } = await api("/search", { method: "POST", body: { q, limit: 12, events } });
		if (!live()) return;
		results.replaceChildren(
			el("p", { class: "label", role: "status" }, hits.length ? plural(hits.length, "result") : "Nothing found"),
			hits.length
				? el("div", { class: "list" }, hits.map((hit) =>
					el("div", { class: "row hit" },
						el("a", { class: "hit-link", href: itemHref(hit.source) },
							el("div", { class: "row-meta" },
								el("span", { class: `label kind-${kindOf(hit.kind)}` }, [kindName(hit.kind), day(hit.at)].filter(Boolean).join(" · ")),
								el("span", { class: "label" }, Number(hit.score ?? 0).toFixed(2))),
							el("div", { class: "row-title" }, hit.title || "Untitled"),
							el("div", { class: "row-text clamp-3" }, plain(hit.text))),
						rateButtons(hit, q))))
				: empty(events ? "Try other words." : "Try other words, or include alerts and chats."),
		);
	} catch (error) {
		if (!(error instanceof SignedOut) && live()) results.replaceChildren(problem(error));
	}
}

/** Matches while typing, from titles and whole words only (no meaning search, so they cost nothing).
 * They show once typing pauses and hide the last results; Enter still runs the full search. */
function asYouType(input, box, results, searched, events, live, go) {
	let timer = 0;
	let asked = 0;
	const words = () => input.value.split(/\s+/).filter(Boolean).join(" ");
	const clear = () => { box.replaceChildren(); results.hidden = false; };
	input.addEventListener("input", () => {
		clearTimeout(timer);
		const q = words();
		if (q.length < 3 || q === searched) return clear();
		timer = setTimeout(async () => {
			const mine = ++asked;
			try {
				const { hits = [] } = await api("/suggest", { method: "POST", body: { q, limit: 8, events } });
				if (mine !== asked || !live() || words() !== q) return;
				results.hidden = true;
				box.replaceChildren(el("div", { class: "list" },
					el("button", { type: "button", class: "row hit suggest-all", onclick: go },
						el("div", { class: "row-title" }, `Search by meaning for \u201C${q}\u201D`)),
					el("p", { class: "label" }, hits.length ? "Matches as you type" : "No titles start with that yet"),
					hits.map((hit) =>
						el("a", { class: "row hit hit-link", href: itemHref(hit.source) },
							el("div", { class: "row-meta" },
								el("span", { class: `label kind-${kindOf(hit.kind)}` }, [kindName(hit.kind), day(hit.at)].filter(Boolean).join(" · "))),
							el("div", { class: "row-title" }, hit.title || "Untitled"),
							el("div", { class: "row-text clamp-1" }, plain(hit.text))))));
			} catch {
				// A convenience only: when it fails, the full search still works.
			}
		}, 220);
	});
}

/** A stroke icon drawn from one path; decoration only, so screen readers skip it. */
function icon(d, size = 20, weight = 2.2) {
	const NS = "http://www.w3.org/2000/svg";
	const svg = document.createElementNS(NS, "svg");
	for (const [name, value] of Object.entries({
		"aria-hidden": "true", width: size, height: size, viewBox: "0 0 24 24", fill: "none",
		stroke: "currentColor", "stroke-width": weight, "stroke-linecap": "round", "stroke-linejoin": "round",
	})) svg.setAttribute(name, value);
	const path = document.createElementNS(NS, "path");
	path.setAttribute("d", d);
	svg.append(path);
	return svg;
}

const arrow = () => icon("M5 12h14M13 6l6 6-6 6");

// ----- memories --------------------------------------------------------------

async function memories({ params, paint }) {
	const showing = ["learned", "retired"].includes(params.get("show")) ? params.get("show") : "all";
	document.title = "Memories · recall";
	const frame = (status, ...body) => page("memories", "gold", null,
		chips(showing, [
			["all", "All", status?.memories], ["learned", "Learned from chats", status?.learned], ["retired", "Retired", status?.retired],
		], (value) => (value === "all" ? "/memories" : `/memories?show=${value}`)),
		...body);
	paint(frame(null, wait(), wait()));

	const load = async () => {
		const [status, data] = await Promise.all([
			api("/status"),
			showing === "retired" ? api("/retired?limit=100") : api(`/memories?limit=200${showing === "learned" ? "&learned=1" : ""}`),
		]);
		const rows = data.memories ?? [];
		const none = {
			all: "No memories yet. Save a fact from Home and it shows up here.",
			learned: "Nothing learned from your chats yet.",
			retired: "Nothing retired. A memory is retired when a newer fact replaces it.",
		}[showing];
		paint(frame(status, rows.length ? el("div", { class: "list" }, rows.map((memory) => memoryRow(memory, reload))) : empty(none)));
	};
	const reload = () => load().catch((error) => { if (!(error instanceof SignedOut)) toast(error.message, { error: true }); });
	await load();
}

// ----- timeline --------------------------------------------------------------

async function timeline({ params, paint }) {
	const showing = ["chat", "digest", "notification"].includes(params.get("show")) ? params.get("show") : "all";
	const since = params.get("since") === "7d" ? "7d" : "24h";
	document.title = "Timeline · recall";
	const href = (show, window = since) => {
		const next = new URLSearchParams();
		if (show !== "all") next.set("show", show);
		if (window !== "24h") next.set("since", window);
		return `/timeline${next.size ? `?${next}` : ""}`;
	};
	const name = since === "7d" ? "last 7 days" : "last 24 hours";
	paint(page(name, "blue", null, wait(), wait()));

	const LIMIT = 500;
	const { events = [] } = await api(`/events?since=${since}&limit=${LIMIT}`);
	const totals = Object.groupBy(events, (event) => kindOf(event.kind));
	const shown = showing === "all" ? events : (totals[showing] ?? []);

	const list = [];
	let heading = "";
	for (const event of shown) {
		const date = dateOf(event.at);
		const label = date ? dayHeading(date) : "";
		if (label !== heading) {
			heading = label;
			list.push(el("h2", { class: "label day" }, label));
		}
		list.push(el("details", { class: "row" },
			el("summary", {},
				el("span", { class: "time" }, clock(event.at)),
				el("span", {},
					el("span", { class: `label kind-${kindOf(event.kind)}` }, kindName(event.kind)),
					el("span", { class: "row-title clamp-2" }, event.title || "Untitled"))),
			el("div", { class: "full" }, event.text)));
	}

	paint(page(name, "blue", null,
		chips(showing, [
			["all", "All", events.length], ["chat", "Chats", totals.chat?.length ?? 0],
			["digest", "Digests", totals.digest?.length ?? 0], ["notification", "Alerts", totals.notification?.length ?? 0],
		], (value) => href(value)),
		shown.length ? el("div", { class: "list" }, list) : empty("Nothing came in during this time."),
		el("div", { class: "foot" },
			el("a", { class: "button quiet", href: href(showing, since === "7d" ? "24h" : "7d") },
				since === "7d" ? "Show the last 24 hours" : "Show the last 7 days"),
			events.length === LIMIT ? el("span", { class: "small muted" }, `Showing the newest ${count(LIMIT)}.`) : null)));
}

// ----- sources ---------------------------------------------------------------

async function sources({ params, paint }) {
	document.title = "Sources · recall";
	paint(page("sources", "blue", null, wait(), wait()));

	const data = await api("/sources?limit=1000");
	const rows = data.sources ?? [];
	const kinds = Object.entries(data.kinds ?? {});
	const showing = kinds.some(([kind]) => kind === params.get("show")) ? params.get("show") : "all";
	const shown = showing === "all" ? rows : rows.filter((row) => row.kind === showing);

	paint(page("sources", "blue", null,
		chips(showing, [["all", "All", data.total], ...kinds.map(([kind, total]) => [kind, kindPlural(kind).replace(/^./, (c) => c.toUpperCase()), total])],
			(value) => (value === "all" ? "/sources" : `/sources?show=${value}`)),
		shown.length
			? el("div", { class: "list" }, shown.map((row) =>
				el("a", { class: "row", href: itemHref(row.id) },
					el("div", { class: "row-meta" },
						el("span", { class: `label kind-${kindOf(row.kind)}` }, [kindName(row.kind), day(row.at)].filter(Boolean).join(" · ")),
						row.chunks > 1 ? el("span", { class: "label" }, `${count(row.chunks)} parts`) : null),
					el("div", { class: "row-title" }, row.title || row.id))))
			: empty("Nothing saved yet."),
		rows.length < (data.total ?? 0) ? el("p", { class: "small muted foot" }, `Showing the newest ${count(rows.length)} of ${count(data.total)}.`) : null));
}

// ----- one item --------------------------------------------------------------

async function item({ params, paint, live }) {
	const id = params.get("id") ?? "";
	document.title = "recall";
	const back = el("button", { class: "button quiet", type: "button", onclick: () => (depth > 0 ? history.back() : navigate("/")) }, "← Back");
	paint(win({ name: "item", heading: "p", cls: "page" }, el("div", {}, back), wait()));

	const data = await api(`/source?${new URLSearchParams({ id })}`);
	if (!live()) return; // another page was opened meanwhile: its title stays
	document.title = `${data.title || "Item"} · recall`;
	const web = /^https?:\/\//i.test(data.id) && URL.canParse(data.id) ? data.id : null;
	// A file that came by mail is kept as it arrived; the server hands it over to this sign-in only.
	const kept = typeof data.original?.key === "string" ? `${API}/original?${new URLSearchParams({ key: data.original.key })}` : null;
	const tags = (data.tags ?? []).filter((tag) => !["memory", "event"].includes(tag));
	const texts = data.chunks ?? [];
	paint(win({ name: kindName(data.kind), tone: toneOf(data.kind), heading: "p", cls: "page", count: day(data.at) },
		el("article", { class: "item" },
			el("div", {}, back),
			el("h1", {}, data.title || "Untitled"),
			tags.length ? el("div", { class: "tags" }, tags.map((tag) => el("span", {}, tag))) : null,
			web ? el("p", {}, el("a", { class: "button", href: web, target: "_blank", rel: "noopener noreferrer" }, "Open the original")) : null,
			kept ? el("p", {}, el("a", { class: "button", href: kept, target: "_blank", rel: "noopener noreferrer" }, "Open the original")) : null,
			texts.map((text) => rich(text)),
			texts.length >= 200 ? el("p", { class: "small muted" }, "Showing the first 200 parts.") : null)));
}

// ----- open items ------------------------------------------------------------
// What sessions left open and nothing has closed. Done takes an item off the list on the
// server; the row stays where it is with Undo until the page is left, and the Closed list
// keeps every closure with Reopen, so nothing depends on a message that disappears. Unverified
// notes and ideas older than a week are left out until asked for: they are caveats and options,
// not tasks, and there are many of them.

const CLOSED_BY = { hand: "by hand", app: "in the app", assistant: "through an assistant" };
// The kinds an item can have, in the order they are offered. "step" is what only you can do.
const OPEN_KINDS = [
	["step", "Yours"], ["todo", "Unfinished"], ["waiting", "Waiting"], ["check", "Unverified"], ["idea", "Ideas"], ["other", "Not sorted"],
];
// What the list is narrowed to. Kept while the app is open, so picking another kind or going back
// keeps it; never put in the address, so what is searched for stays out of the request logs.
const openFind = { q: "", project: "", age: "" };
const NO_PROJECT = "-"; // no project is ever called this
const OPEN_AGES = [["", "any age"], ["7", "older than a week"], ["30", "older than a month"]];
const openKindName = (kind) => OPEN_KINDS.find(([value]) => value === kind)?.[1] ?? "Not sorted";

async function openItems({ params, paint }) {
	const showing = params.get("show") === "closed" ? "closed" : "open";
	const days = params.get("days") === "90" ? 90 : 14;
	const old = params.get("old") === "1";
	document.title = `${showing === "closed" ? "Closed" : "Open"} items · recall`;
	const frame = (total, ...body) => page("open items", "violet", null,
		chips(showing, [["open", "Open", total], ["closed", "Closed"]], (value) => (value === "open" ? "/open" : "/open?show=closed")),
		...body);
	paint(frame(undefined, wait(), wait()));

	if (showing === "closed") {
		const load = async () => {
			const [open, data] = await Promise.all([api("/open"), api("/open/closed?limit=60")]);
			const rows = data.closed ?? [];
			paint(frame(open.total, rows.length
				? el("div", { class: "list" }, rows.map((row) => closedRow(row, reload)))
				: empty("Nothing has been closed yet. An item leaves the list when a later session settles it, or when you mark it done.")));
		};
		const reload = () => load().catch((error) => { if (!(error instanceof SignedOut)) toast(error.message, { error: true }); });
		return load();
	}

	const data = await api(`/open?days=${days}${old ? "&old=1" : ""}`);
	const tally = { ...(data.kinds ?? {}) };
	let total = data.total ?? 0;
	// Your own steps first: they are what the list is for. Everything else is one tap away.
	const asked = params.get("kind");
	const kind = asked === "all" || OPEN_KINDS.some(([value]) => value === asked) ? asked : (tally.step ? "step" : "all");
	const link = (to, span = days, older = old) => {
		const query = new URLSearchParams();
		if (to !== "step") query.set("kind", to);
		if (span !== 14) query.set("days", String(span));
		if (older) query.set("old", "1");
		return query.size ? `/open?${query}` : "/open";
	};
	const kinds = () => chips(kind, [
		...OPEN_KINDS.filter(([value]) => tally[value] || value === kind).map(([value, name]) => [value, name, tally[value] ?? 0]),
		["all", "All", total],
	], (value) => link(value), "Kind");
	const setCount = (chip, value) => {
		const shown = main.querySelector(`.chips a[data-chip="${chip}"] .count`);
		if (shown) shown.textContent = count(value);
	};
	const changed = (by, of) => {
		total += by;
		tally[of] = (tally[of] ?? 0) + by;
		setCount("open", total);
		setCount("all", total);
		setCount(of, tally[of]);
	};
	const notes = (data.notes ?? [])
		.map((note) => ({ ...note, items: note.items.filter((item) => kind === "all" || (item.kind ?? "other") === kind) }))
		.filter((note) => note.items.length);
	const other = days === 14
		? el("a", { href: link(kind, 90) }, "Show the last 90 days")
		: el("a", { href: link(kind, 14) }, "Show the last 14 days");
	const hidden = data.hidden ?? 0;
	const older = old
		? el("p", { class: "small muted open-foot" }, "Showing unverified notes and ideas older than a week too. ",
			el("a", { href: link(kind, days, false) }, "Hide them"))
		: hidden
			? el("p", { class: "small muted open-foot" },
				`${count(hidden)} unverified ${hidden === 1 ? "note or idea" : "notes and ideas"} older than a week ${hidden === 1 ? "is" : "are"} hidden. `,
				el("a", { href: link(kind, days, true) }, hidden === 1 ? "Show it" : "Show them"))
			: null;
	const entries = []; // every row on the page: its item, its note, and how to mark it closed
	const list = notes.length
		? el("div", { class: "open-notes" }, notes.map((note) => openNote(note, changed, kind === "all", entries)))
		: null;
	const tools = list ? openTools(list, entries, days) : null;
	paint(frame(total,
		total ? kinds() : null,
		tools?.find,
		list
			? [list, tools.none, tools.bar]
			: empty(total ? "Nothing of this kind is open." : `Nothing is open from the last ${data.days ?? days} days.`),
		el("p", { class: "small muted open-foot" }, `From the sessions of the last ${data.days ?? days} days. `, other),
		older));
}

/** Narrowing the list by words, project and age, and closing many items at once. Selecting is a
 *  mode of its own, so the list stays plain until it is asked for. Only rows that are on screen
 *  can be selected: whatever a filter hides is let go, and is never closed unseen. */
function openTools(list, entries, days) {
	const projects = [...new Set(entries.map(({ note }) => note.project ?? NO_PROJECT))].sort();
	const ages = OPEN_AGES.filter(([value]) => Number(value) < days);
	if (openFind.project && !projects.includes(openFind.project)) openFind.project = "";
	if (!ages.some(([value]) => value === openFind.age)) openFind.age = "";

	const words = el("input", { type: "search", placeholder: "Find in this list", "aria-label": "Find in this list", autocomplete: "off", spellcheck: "false" });
	words.value = openFind.q;
	const choice = (key, label, options) => {
		const box = el("select", { "aria-label": label }, options.map(([value, name]) => el("option", { value }, name)));
		box.value = openFind[key];
		box.addEventListener("change", () => { openFind[key] = box.value; narrow(); });
		return box;
	};
	const start = el("button", { class: "button", type: "button", onclick: () => selecting(true) }, "Select");
	const find = el("div", { class: "open-find", role: "search" }, words,
		projects.length > 1 ? choice("project", "Project", [["", "any project"], ...projects.map((name) => [name, name === NO_PROJECT ? "no project" : name])]) : null,
		ages.length > 1 ? choice("age", "Age", ages) : null,
		start);
	const none = el("p", { class: "small muted", hidden: true }, "Nothing here matches.");

	const all = el("input", { type: "checkbox" });
	const tally = el("span", { role: "status" });
	const done = el("button", { class: "button primary", type: "button", onclick: () => close("done") }, "Done");
	const drop = el("button", { class: "button", type: "button", onclick: () => close("dropped") }, "Drop");
	const picking = el("div", { class: "open-bar" },
		el("label", { class: "check" }, all, "All shown"), tally,
		el("span", { class: "open-bar-end" }, done, drop, el("button", { class: "button quiet", type: "button", onclick: () => selecting(false) }, "Cancel")));
	const bar = el("div", { class: "open-bar-slot" });

	const shown = () => entries.filter(({ row }) => !row.hidden && !row.classList.contains("closed"));
	const picked = () => shown().filter(({ box }) => box.checked);
	const recount = () => {
		const [some, of] = [picked().length, shown().length];
		all.checked = of > 0 && some === of;
		all.indeterminate = some > 0 && some < of;
		tally.textContent = `${count(some)} of ${count(of)}`;
		for (const button of [done, drop]) button.disabled = some === 0;
	};
	const narrow = () => {
		const wanted = openFind.q.toLowerCase().split(/\s+/).filter(Boolean);
		const before = openFind.age ? Date.now() - Number(openFind.age) * 86_400_000 : Infinity;
		for (const { item, note, row, box } of entries) {
			const text = `${item.text} ${note.title}`.toLowerCase();
			row.hidden = !(wanted.every((word) => text.includes(word))
				&& (!openFind.project || (note.project ?? NO_PROJECT) === openFind.project)
				&& (before === Infinity || (dateOf(note.at)?.getTime() ?? Infinity) < before));
			if (row.hidden) box.checked = false;
		}
		for (const group of list.children) group.hidden = !group.querySelector(".open-row:not([hidden])");
		none.hidden = entries.some(({ row }) => !row.hidden);
		recount();
	};
	const selecting = (on) => {
		list.classList.toggle("selecting", on);
		start.hidden = on;
		for (const { box } of entries) box.checked = false;
		bar.replaceChildren(...(on ? [picking] : []));
		recount();
		(on ? all : start).focus({ preventScroll: true });
	};
	const mark = (ids, closed) => {
		const those = new Set(ids);
		for (const entry of entries) if (those.has(entry.item.id)) entry.mark(closed);
	};
	const close = async (how) => {
		const button = how === "done" ? done : drop;
		const ids = picked().map(({ item }) => item.id);
		if (!ids.length || !busy(button, true)) return;
		try {
			const answer = await api("/open/close", { method: "POST", body: { ids, how } });
			mark([...answer.closed, ...answer.already], true);
			selecting(false);
			if (answer.missing.length) toast(`${plural(answer.missing.length, "item")} could not be closed: no session lists ${answer.missing.length === 1 ? "it" : "them"} any more. Reload the page.`, { error: true });
			if (answer.closed.length) offerUndo(answer.closed, how);
		} catch (error) {
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		} finally {
			busy(button, false);
		}
	};
	// Stays until it is used, dismissed or another selection begins: a wrong batch is easy to miss.
	const offerUndo = (ids, how) => {
		const undo = el("button", { class: "button", type: "button", onclick: async () => {
			if (!busy(undo, true)) return;
			try {
				await api("/open/reopen", { method: "POST", body: { ids } });
				mark(ids, false);
				bar.replaceChildren();
				recount();
				start.focus({ preventScroll: true });
				toast("Back on the list");
			} catch (error) {
				busy(undo, false);
				if (!(error instanceof SignedOut)) toast(error.message, { error: true });
			}
		} }, "Undo all");
		const said = `${plural(ids.length, "item")} ${how === "done" ? "marked done" : "dropped"}`;
		bar.replaceChildren(el("div", { class: "open-bar" }, el("span", {}, said),
			el("span", { class: "open-bar-end" }, undo,
				el("button", { class: "button quiet", type: "button", onclick: () => { bar.replaceChildren(); start.focus({ preventScroll: true }); } }, "Dismiss"))));
		announce(said, false);
		undo.focus({ preventScroll: true });
	};

	words.addEventListener("input", () => { openFind.q = words.value; narrow(); });
	all.addEventListener("change", () => { for (const { box } of shown()) box.checked = all.checked; recount(); });
	list.addEventListener("change", recount);
	narrow();
	return { find, none, bar };
}

function openNote(note, changed, labelled, entries) {
	const where = note.folder ?? (note.kind === "hermes" ? "Hermes" : null);
	return el("div", { class: "open-note" },
		el("p", { class: "label kind-session" }, [day(note.at), where].filter(Boolean).join(" · ")),
		el("h2", {}, el("a", { href: itemHref(note.source) }, note.title)),
		el("ul", { class: "open-list", role: "list" }, note.items.map((item) => openRow(item, changed, labelled, entries && { note, entries }))));
}

function openRow(item, changed, labelled, select) {
	const textId = `open-${item.id.replace(/[^0-9a-z]/g, "-")}`;
	const button = el("button", { class: "button quiet", type: "button", "aria-describedby": textId }, "Done");
	const box = select ? el("input", { type: "checkbox", "aria-labelledby": textId }) : null;
	const row = el("li", { class: "open-row" },
		box ? el("label", { class: "check open-pick" }, box) : null,
		el("div", {},
			el("p", { id: textId }, inline(item.text)),
			labelled ? el("p", { class: "small muted" }, openKindName(item.kind)) : null),
		button);
	const mark = (closing) => {
		if (row.classList.contains("closed") === closing) return;
		row.classList.toggle("closed", closing);
		button.textContent = closing ? "Undo" : "Done";
		if (box) box.disabled = closing;
		changed(closing ? -1 : 1, item.kind ?? "other");
	};
	select?.entries.push({ item, note: select.note, row, box, mark });
	button.addEventListener("click", async () => {
		if (!busy(button, true)) return;
		const closing = !row.classList.contains("closed");
		try {
			await api(`/open/${encodeURIComponent(item.id)}/${closing ? "done" : "reopen"}`, { method: "POST" });
			mark(closing);
			toast(closing ? "Marked done" : "Back on the list");
		} catch (error) {
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		} finally {
			busy(button, false);
		}
	});
	return row;
}

function closedRow(row, after) {
	const how = { done: "Done", dropped: "Dropped", carried: "Carried forward" }[row.how] ?? "Closed";
	const session = row.by?.startsWith("session:");
	const textId = `closed-${row.id.replace(/[^0-9a-z]/g, "-")}`;
	const reopen = async (event) => {
		const button = event.currentTarget;
		if (!busy(button, true)) return;
		try {
			await api(`/open/${encodeURIComponent(row.id)}/reopen`, { method: "POST" });
			toast("Back on the list");
			after();
		} catch (error) {
			busy(button, false);
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		}
	};
	return el("div", { class: "row" },
		el("div", { class: "row-meta" },
			el("span", { class: "label kind-session" }, [how, day(row.at)].filter(Boolean).join(" · "))),
		el("p", { id: textId }, inline(row.text)),
		row.why ? el("p", { class: "small muted" }, row.why) : null,
		el("p", { class: "small muted" },
			session ? ["Closed by a later session: ", el("a", { href: itemHref(row.by) }, "open its note")] : `Closed ${CLOSED_BY[row.by] ?? "by hand"}`,
			row.title ? ` · from “${row.title}”` : null),
		el("div", { class: "row-actions" },
			el("button", { class: "button quiet", type: "button", "aria-describedby": textId, onclick: reopen }, "Reopen")));
}

// ----- stack: what this machine uses now ----------------------------------------------
// One value per job. The value it replaces is kept with the dates it was used, and the machine checks
// the ones that have a check every ten minutes (`recall doctor`). Every assistant reads this list.

const stackHref = (id) => `/stack/job?${new URLSearchParams({ id })}`;
const SET_BY = { app: "the app", assistant: "an assistant", cli: "the command line", imported: "the old file" };

/** Whether the machine agreed at the last check, as a dot colour and words. */
function checkState(job) {
	if (!job.check) return { tone: "none", text: "no check" };
	if (job.status === "approval") return { tone: "attention", text: "needs approval on this machine" };
	if (job.status === "stale") return { tone: "attention", text: "check overdue" };
	if (!job.result) return { tone: "wait", text: "not checked yet" };
	if (job.result.ok) return { tone: "ok", text: "the machine agrees" };
	return { tone: "bad", text: "the machine disagrees" };
}

function checkLabel(job, state) {
	const at = job.status !== "approval" && job.result?.at;
	return at ? `${state.text} · ${day(at)} at ${clock(at)}` : state.text;
}

function stackRow(job) {
	const state = checkState(job);
	return el("li", { class: "stack-row" },
		el("a", { href: stackHref(job.id) },
			el("span", { class: `dot dot-${state.tone}`, "aria-hidden": "true" }),
			el("span", { class: "stack-main" },
				el("span", { class: "label" }, job.job),
				el("span", { class: "stack-value" }, job.value),
				job.was.length ? el("span", { class: "small muted" }, `was ${job.was.join(", ")}`) : null,
				job.check ? el("span", { class: "small muted" }, checkLabel(job, state)) : null)));
}

/** A labelled text field. */
function field(label, props) {
	const id = `f-${props.name}`;
	const { multiline, value, ...rest } = props;
	const input = multiline
		? el("textarea", { id, autocomplete: "off", ...rest }, value ?? "")   // a textarea's text is its content
		: el("input", { id, type: "text", autocomplete: "off", value, ...rest });
	return el("div", { class: "field" }, el("label", { for: id }, label), input);
}

/** Send one change to the stack; returns the job as recall now has it, or null when it failed. */
async function setStack(body, button) {
	if (!busy(button, true)) return null;
	try {
		return (await api("/stack", { method: "POST", body })).item;
	} catch (error) {
		if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		return null;
	} finally {
		busy(button, false);
	}
}

function addJobForm() {
	const add = el("button", { class: "button", type: "submit" }, "Add");
	const form = el("form", { class: "stack-form" },
		field("Job", { name: "job", placeholder: "e.g. terminal", maxlength: "60", required: true }),
		field("Uses", { name: "value", placeholder: "e.g. Ghostty", maxlength: "120", required: true }),
		add);
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		const data = new FormData(form);
		const job = await setStack({ revision: "new", job: data.get("job").trim(), value: data.get("value").trim() }, add);
		if (job) navigate(stackHref(job.id));
	});
	return el("details", { class: "stack-add" }, el("summary", {}, "Add a job"), form);
}

const STACK_VIEW = "recall-stack-view"; // list or cards, as last chosen on this device

/** The jobs by group, groups in the order their first job was added; jobs without one last. */
function stackGroups(jobs) {
	const groups = new Map();
	for (const job of jobs) {
		const name = job.group || "other";
		if (!groups.has(name)) groups.set(name, []);
		groups.get(name).push(job);
	}
	const other = groups.get("other");
	if (other) { groups.delete("other"); groups.set("other", other); }
	return [...groups];
}

function stackCards(jobs) {
	return el("div", { class: "stack-cards" }, stackGroups(jobs).map(([name, members]) => {
		const bad = members.filter((job) => checkState(job).tone === "bad").length;
		return win({ name, tone: bad ? "gold" : "blue", count: bad ? `${bad} disagree` : count(members.length), heading: "h2", cls: "stack-card" },
			el("ul", { class: "stack-list", role: "list" }, members.map(stackRow)));
	}));
}

async function stackPage({ params, paint }) {
	document.title = "Stack · recall";
	const asked = params.get("view");
	if (asked === "list" || asked === "cards") localStorage.setItem(STACK_VIEW, asked);
	const view = asked === "list" || asked === "cards" ? asked : localStorage.getItem(STACK_VIEW) === "cards" ? "cards" : "list";
	paint(page("stack", "blue", null, wait()));
	const data = await api("/stack");
	const jobs = data.items ?? [];
	const bad = jobs.filter((job) => checkState(job).tone === "bad");
	paint(page("stack", "blue", plural(jobs.length, "job"),
		el("p", { class: "small muted" }, "What this machine uses now. The machine runs approved checks every ten minutes. Checks older than 30 minutes are overdue."),
		el("a", { class: "stack-inbox", href: "/stack/conflicts" }, "Review memory conflicts →"),
		jobs.length ? chips(view, [["list", "List"], ["cards", "Cards"]], (value) => `/stack?view=${value}`, "View") : null,
		bad.length ? el("div", { class: "notice", "data-error": true },
			el("p", {}, el("strong", {}, `The machine disagrees about ${bad.map((job) => job.job).join(", ")}.`),
				" Change the machine, or change the value here.")) : null,
		!jobs.length
			? empty("Nothing is on the stack yet. Add a job: what it is for and what you use for it.")
			: view === "cards" ? stackCards(jobs) : el("ul", { class: "stack-list", role: "list" }, jobs.map(stackRow)),
		addJobForm(),
		el("p", { class: "small muted" }, data.checked ? `Last checked ${day(data.checked)} at ${clock(data.checked)}.` : "The machine has not checked anything yet.")));
}

function conflictRow(item) {
	const save = async (button, action, fact) => {
		if (!busy(button, true)) return;
		try {
			await api("/stack/conflicts", { method: "POST", body: { id: item.id, action, fact } });
			toast({ correct: "Memory corrected", historical: "Moved to Retired", dismiss: "Dismissed", reopen: "Reopened" }[action]);
			show({ y: scrollY });
		} catch (error) {
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		} finally { busy(button, false); }
	};
	const action = (name, label) => el("button", { type: "button", class: "button quiet", onclick: async (event) => {
		const button = event.currentTarget;
		if (name === "historical" && !await ask({ title: "Keep this memory as history?",
			text: "It will leave active search. You can restore it from Retired.", yes: "Move to Retired" })) return;
		await save(button, name);
	} }, label);
	const submit = el("button", { type: "submit", class: "button primary" }, "Save correction");
	const edit = el("form", { class: "conflict-edit" },
		el("textarea", { "aria-label": "Corrected memory", required: true, maxlength: "2000", rows: 4 }, item.text), submit);
	edit.addEventListener("submit", (event) => {
		event.preventDefault();
		save(submit, "correct", edit.querySelector("textarea").value.trim());
	});
	return el("article", { class: "row conflict" },
		el("p", { class: "small muted" }, item.change),
		el("p", { class: "stack-value" }, item.text),
		item.dismissed ? el("div", { class: "row-actions" }, action("reopen", "Reopen")) : [
			el("div", { class: "row-actions" }, action("historical", "Keep as history"), action("dismiss", "Dismiss")),
			el("details", { class: "stack-add" }, el("summary", {}, "Correct memory"), edit),
		]);
}

async function stackConflicts({ params, paint }) {
	document.title = "Memory conflicts · recall";
	paint(page("memory conflicts", "gold", null, wait()));
	const { items } = await api("/stack/conflicts");
	const dismissed = params.get("show") === "dismissed";
	const pending = items.filter((i) => !i.dismissed).length;
	const visible = items.filter((i) => i.dismissed === dismissed);
	paint(page("memory conflicts", "gold", plural(pending, "open conflict"),
		el("a", { href: "/stack" }, "← Stack"),
		el("p", { class: "small muted" }, "These memories mention a previous stack value. Dismiss keeps the memory searchable. History moves it to ",
			el("a", { href: "/memories?show=retired" }, "Retired"), "."),
		chips(dismissed ? "dismissed" : "open", [["open", "Open", pending], ["dismissed", "Dismissed", items.length - pending]],
			(value) => `/stack/conflicts?show=${value}`),
		visible.length ? visible.map(conflictRow) : empty(dismissed ? "No dismissed conflicts." : "No memory conflicts to review.")));
}

/** "Dec 14 – Dec 17", or what is known of it. */
function span(from, to) {
	if (!from && !to) return "before the stack";
	if (!from) return `until ${day(to)}`;
	return to ? `${day(from)} – ${day(to)}` : `since ${day(from)}`;
}

async function stackJob({ params, paint }) {
	const id = params.get("id") ?? "";
	document.title = "Stack · recall";
	paint(page("stack", "blue", null, wait()));
	const data = await api("/stack");
	const job = (data.items ?? []).find((each) => each.id === id);
	if (!job) {
		return paint(page("stack", "blue", null, empty("This job is not on the stack."), el("a", { class: "button", href: "/stack" }, "Back to the stack")));
	}
	document.title = `${job.job} · stack · recall`;
	const state = checkState(job);

	const change = el("button", { class: "button primary", type: "submit" }, "Change");
	const changeForm = el("form", { class: "stack-form" },
		field("Uses now", { name: "value", value: job.value, maxlength: "120", required: true }), change);
	changeForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		const value = new FormData(changeForm).get("value").trim();
		if (value === job.value) return;
		if (await setStack({ revision: job.revision, job: job.job, value }, change)) {
			toast(`${job.job} is now ${value}`);
			show();
		}
	});

	const save = el("button", { class: "button", type: "submit" }, "Save check");
	const checkForm = el("form", { class: "stack-form stack-check" },
		field("Command the machine runs", { name: "check", value: job.check, maxlength: "500", multiline: true, spellcheck: "false", placeholder: "e.g. grep -i terminal ~/.config/niri/dms/binds.kdl" }),
		field("Its output contains", { name: "expect", value: job.expect, maxlength: "120", placeholder: "e.g. ghostty" }),
		save);
	checkForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		const data = new FormData(checkForm);
		if (await setStack({ revision: job.revision, job: job.job, value: job.value, check: data.get("check").trim(), expect: data.get("expect").trim() }, save)) {
			toast(data.get("check").trim() ? "Check saved. New commands need approval on this machine." : "Check removed");
			show();
		}
	});

	const keep = el("button", { class: "button", type: "submit" }, "Save group");
	const groups = [...new Set((data.items ?? []).map((each) => each.group).filter(Boolean))];
	const groupForm = el("form", { class: "stack-form" },
		field("Group", { name: "group", value: job.group, maxlength: "40", list: "stack-groups", placeholder: "e.g. desktop" }),
		el("datalist", { id: "stack-groups" }, groups.map((name) => el("option", { value: name }))),
		keep);
	groupForm.addEventListener("submit", async (event) => {
		event.preventDefault();
		const group = new FormData(groupForm).get("group").trim();
		if (group === job.group) return;
		if (await setStack({ revision: job.revision, job: job.job, value: job.value, group }, keep)) {
			toast(group ? `${job.job} is in ${group}` : `${job.job} has no group`);
			show();
		}
	});

	const remove = async (event) => {
		const button = event.currentTarget;
		if (!(await ask({ title: `Take ${job.job} off the stack?`, text: "Its values stay known as old names, so recall still finds notes that name them.", yes: "Remove" }))) return;
		if (!busy(button, true)) return;
		try {
			await api(`/stack/${encodeURIComponent(job.id)}?revision=${encodeURIComponent(job.revision)}`, { method: "DELETE" });
			toast(`Removed ${job.job}`);
			navigate("/stack");
		} catch (error) {
			busy(button, false);
			if (!(error instanceof SignedOut)) toast(error.message, { error: true });
		}
	};

	const timeline = [{ value: job.value, since: job.since, until: null, by: job.by, now: true }, ...(job.history ?? [])];
	paint(page(job.job, "blue", null,
		el("p", { class: "stack-now" }, job.value),
		el("p", { class: "small muted" },
			el("span", { class: `dot dot-${state.tone}`, "aria-hidden": "true" }), ` ${checkLabel(job, state)}`),
		changeForm,
		el("h2", { class: "stack-heading" }, "History"),
		el("ol", { class: "stack-history", role: "list" }, timeline.map((entry) =>
			el("li", { class: entry.now ? "now" : null },
				el("span", { class: "stack-value" }, entry.value),
				el("span", { class: "small muted" }, [entry.now ? "now" : null, span(entry.since, entry.until),
					entry.by ? `set by ${SET_BY[entry.by] ?? entry.by}` : null].filter(Boolean).join(" · ")),
				!entry.now && entry.value !== job.value ? el("button", {
					type: "button", class: "button quiet", "aria-label": `Restore ${entry.value} in recall`,
					onclick: async (event) => {
						if (await setStack({ job: job.job, revision: job.revision, value: entry.value }, event.currentTarget)) {
							toast(`Restored ${entry.value} in recall`);
							show();
						}
					},
				}, "Restore in recall") : null))),
		job.was.length ? el("p", { class: "small muted" }, "recall looks for notes that still name an old value every hour. ",
			el("a", { href: itemHref("stale:notes") }, "See what it found")) : null,
		el("details", { class: "stack-add", open: ["attention", "bad"].includes(state.tone) },
			el("summary", {}, job.check ? "the machine's check" : "Add a check"),
			el("p", { class: "small muted" }, "Approve new or changed commands on this machine with ", el("code", {}, `recall stack approve ${job.id}`),
				". Only successful commands with matching output pass."),
			checkForm,
			job.result?.output ? [el("p", { class: "label" }, "Last output"), el("pre", { class: "stack-output" }, job.result.output)] : null),
		el("details", { class: "stack-add" },
			el("summary", {}, job.group ? `Group: ${job.group}` : "Add to a group"),
			el("p", { class: "small muted" }, "The stack's Cards view puts the jobs of one group together."),
			groupForm),
		el("div", { class: "row-actions" },
			el("button", { class: "button quiet danger", type: "button", onclick: remove }, "Remove from the stack"))));
}

// ----- profile ---------------------------------------------------------------

async function profile({ paint }) {
	document.title = "Profile · recall";
	paint(page("what recall has learned", "gold", null, wait()));

	const [doc, status] = await Promise.all([api("/profile"), api("/status")]);
	const waiting = status.unread_turns ?? 0;
	paint(page("what recall has learned", "gold", doc.written ? `written ${day(doc.written)}` : null,
		doc.text
			? rich(doc.text)
			: empty("No profile yet. recall writes one after it has read a few of your Hermes chats."),
		el("p", { class: "small muted" },
			waiting ? `${plural(waiting, "exchange")} waiting to be read.` : "Every chat has been read.",
			status.last_read ? ` Last read ${day(status.last_read)} at ${clock(status.last_read)}.` : ""),
		chips("", [["learned", "Learned facts", status.learned], ["retired", "Retired", status.retired]], (value) => `/memories?show=${value}`)));
}

// ----- moving between pages --------------------------------------------------

const VIEWS = {
	"/": home, "/search": search, "/memories": memories, "/timeline": timeline,
	"/sources": sources, "/item": item, "/profile": profile, "/open": openItems,
	"/stack": stackPage, "/stack/job": stackJob, "/stack/conflicts": stackConflicts,
};
const TABS = {
	"/": "home", "/search": "search", "/memories": "memories", "/timeline": "timeline", "/open": "open",
	"/stack": "stack", "/stack/job": "stack", "/stack/conflicts": "stack",
};
let turn = 0; // which page load is current; an older one must not paint
let depth = 0; // pages opened inside the app, so Back knows whether there is one to go back to

// On Back the browser puts the scroll where it was before the page's data has arrived, while the
// page is still a short placeholder, and so loses the place. Each entry in the history keeps its
// own place instead, and show() returns to it once the page is whole.
history.scrollRestoration = "manual";
let placing = false; // a place is waiting to be returned to: scrolling until then is not the reader's
let noting;

function notePlace() {
	clearTimeout(noting);
	try {
		history.replaceState({ ...history.state, y: Math.round(scrollY) }, "");
	} catch {
		// Safari allows only so many of these in a short time. The next pause in scrolling notes it.
	}
}

addEventListener("scroll", () => {
	clearTimeout(noting);
	noting = setTimeout(() => { if (!placing) notePlace(); }, 150);
}, { passive: true });

/** Change the page with a short cross-fade (app.css) where the browser has view transitions. */
function change(update) {
	if (!document.startViewTransition) return update();
	// Skipped when the tab is hidden or another change overtakes it; the page is changed all the same.
	document.startViewTransition(() => { update(); }).ready.catch(() => {});
}

async function show({ focus = false, y = 0 } = {}) {
	const mine = ++turn;
	placing = y > 0;
	const url = new URL(location.href);
	const view = VIEWS[url.pathname];
	const live = () => mine === turn;
	const paint = (...nodes) => { if (live()) main.replaceChildren(...nodes.filter(Boolean)); };
	document.body.classList.remove("signed-out");
	for (const tab of document.querySelectorAll(".tabs a")) {
		if (tab.dataset.tab === TABS[url.pathname]) tab.setAttribute("aria-current", "page");
		else tab.removeAttribute("aria-current");
	}
	if (focus) main.focus({ preventScroll: true });
	if (!view) {
		placing = false;
		document.title = "Not found · recall";
		return paint(page("not found", "blue", null, el("p", {}, el("strong", {}, "There is nothing at this address.")), el("a", { class: "button", href: "/" }, "Go to Home")));
	}
	try {
		await view({ params: url.searchParams, paint, live });
	} catch (error) {
		if (!(error instanceof SignedOut)) paint(problem(error));
	}
	if (!live()) return;
	if (y > 0) scrollTo(0, y);
	placing = false;
	offerDraft();
}

function navigate(href) {
	notePlace();
	history.pushState({}, "", href);
	depth++;
	change(() => {
		scrollTo(0, 0);
		show({ focus: true });
	});
}

document.addEventListener("click", (event) => {
	if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
	const link = event.target.closest?.("a[href]");
	if (!link || link.target) return;
	if (link.classList.contains("skip")) {
		event.preventDefault();
		return main.focus();
	}
	const to = new URL(link.href, location.href);
	if (to.origin !== location.origin || !(to.pathname in VIEWS)) return; // sign-in and outside links load normally
	event.preventDefault();
	if (to.href === location.href) return show();
	// A window on the desk grows into the page it opens (app.css, page-win): it carries the page's
	// name for the length of the change. The desk is replaced by then, so nothing is left to clear.
	link.closest(".desk .win")?.classList.add("going");
	navigate(to.pathname + to.search);
});

// Back and Forward change the page at once: a phone animates its own swipe back, and a fade on
// top of that would play twice.
addEventListener("popstate", (event) => {
	clearTimeout(noting);
	depth = Math.max(0, depth - 1);
	show({ y: event.state?.y });
});

// Back online: reload a page that failed to load.
addEventListener("online", () => { if (main.querySelector("[data-error]")) show(); });

// The one place a script's address is handed to the browser. The app's headers require Trusted
// Types, so the address has to come from a named policy, and this policy knows a single one.
const WORKER = "/sw.js";
const scripts = (window.trustedTypes ?? { createPolicy: (name, rules) => rules }).createPolicy("recall", {
	createScriptURL(url) {
		if (url !== WORKER) throw new TypeError(`not a script of this app: ${url}`);
		return url;
	},
});
if ("serviceWorker" in navigator) {
	try {
		navigator.serviceWorker.register(scripts.createScriptURL(WORKER)).catch(() => {});
	} catch {
		// The app works without its offline copy.
	}
}

show({ y: history.state?.y }); // after a reload, back to where the page was
