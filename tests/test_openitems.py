import json
from datetime import datetime, timedelta, timezone

import pytest

from recall import chunk, openitems
from recall.openitems import Item, Session

NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)


def note(done="- Built the thing.", still=("Nothing is pushed.", "The token needs renewing.")):
    body = f"Claude Code session in ~/Projects/x.\n\n## Done\n{done}\n\n## Decisions\n- Kept it simple, because it works."
    if still:
        body += "\n\n## Still open\n" + "\n".join(f"- {s}" for s in still)
    return body + "\n\n## Where\n- ~/Projects/x"


def rows(source, day, text, cwd="/srv/x", tags=("session-note", "claude"), title=None):
    return [{"source": source, "title": title or f"Session: {source}", "chunk_index": i, "text": t, "tags": list(tags),
             "created_at": NOW - timedelta(days=20 - day), "session": {"cwd": cwd}}
            for i, t in enumerate(chunk.split(text))]


class FakeStore:
    def __init__(self):
        self.closures, self.marks, self.sorted = {}, {}, {}

    def closed(self, ids):
        return set(ids) & set(self.closures)

    def close(self, item, how, why, by, now, quote=""):
        self.closures[item.id] = {"_id": item.id, "text": item.text, "source": item.source, "how": how, "why": why, "by": by}

    def close_many(self, items, how, why, by, now):
        new = [i for i in items if i.id not in self.closures]
        for item in new:
            self.close(item, how, why, by, now)
        return {i.id for i in new}

    def orphans(self, sources):
        return [dict(c) for c in self.closures.values() if c.get("source") in sources and "carried_to" not in c]

    def carry(self, old, item, now):
        self.closures[item.id] = {**old, "_id": item.id, "text": item.text, "source": item.source, "carried_from": old["_id"]}
        self.closures[old["_id"]]["carried_to"] = item.id

    def kinds(self, sources):
        return {i: k for s in sources for i, k in self.sorted.get(s, {}).items()}

    def set_kinds(self, source, kinds, now):
        self.sorted[source] = dict(kinds)

    def looked_at(self, source):
        return self.marks.get(source)

    def mark(self, source, digest, closed, now):
        self.marks[source] = digest


def answer(*closed):
    """A first-call reply; each closure is (id, how, why) or (id, how, why, quote)."""
    return json.dumps({"closed": [dict(zip(("id", "how", "why", "quote"), (*c, "Pushed everything.")[:4])) for c in closed]})


def agree(*ids):
    return json.dumps({"verdicts": [{"id": i, "settled": True} for i in ids]})


def asker(first, second=None):
    """The two calls of decide(): the proposal, then the review (which agrees with everything by default)."""
    def ask(system, text, schema):
        if schema is openitems.REVIEW_SCHEMA:
            return second if second is not None else agree(*[c["id"] for c in json.loads(first)["closed"]])
        return first
    return ask


def test_an_item_keeps_its_id_through_spacing_and_case_but_not_across_notes():
    a = openitems.item_id("session:a", "Nothing is pushed.")
    assert a == openitems.item_id("session:a", "  nothing  is PUSHED") and a.startswith("open:") and len(a) == 17
    assert a != openitems.item_id("session:b", "Nothing is pushed.")
    assert a != openitems.item_id("session:a", "Nothing is merged.")


def test_sections_returns_the_named_parts_with_their_headings():
    text = note()
    assert openitems.sections(text, ("done", "decisions")) == "## Done\n- Built the thing.\n\n## Decisions\n- Kept it simple, because it works."
    assert openitems.sections(text, ("where",)) == "## Where\n- ~/Projects/x"
    assert openitems.sections("no headings here", ("done",)) == ""


def test_read_notes_puts_chunks_back_together_newest_first():
    long = note(done="\n".join(f"- Step {i}: " + "words " * 50 for i in range(12)), still=("One thing.", "One thing.", "Another."))
    data = rows("session:old", 1, long) + rows("session:hermes:new", 5, note(still=()), tags=("session-note", "hermes"))
    new, old = openitems.read_notes(data)
    assert (new.source, new.kind, new.items) == ("session:hermes:new", "hermes", [])
    assert [i.text for i in old.items] == ["One thing.", "Another."]           # the same bullet twice is one item
    assert old.items[0] == Item(openitems.item_id("session:old", "One thing."), "One thing.", "session:old", "Session: session:old", old.when)
    assert old.folder == "/srv/x" and old.text.count("Step 3:") == 1 and len(old.digest) == 16


def sessions():
    return openitems.read_notes(
        rows("session:far", 2, note(still=("Far away.",)), cwd="/srv/other")
        + rows("session:near", 3, note(still=("Related elsewhere.",)), cwd="/srv/other")
        + rows("session:same", 4, note(still=("First.", "Second.")))
        + rows("session:new", 10, note(done="- Pushed everything.", still=("A new thing to do.",)))
        + rows("session:later", 12, note(still=("From the future.",)))
    )


def test_a_note_is_shown_earlier_open_items_from_its_folder_or_close_in_meaning():
    all_ = sessions()
    new = next(s for s in all_ if s.source == "session:new")
    shown = openitems.shown_to(new, all_, set(), {"session:near"})
    assert [i.text for i in shown] == ["First.", "Second.", "Related elsewhere."]      # newest note first; not its own, not later ones
    closed = {openitems.item_id("session:same", "First.")}
    assert [i.text for i in openitems.shown_to(new, all_, closed, set())] == ["Second."]
    old = Session("session:ancient", "t", new.when - timedelta(days=openitems.LOOKBACK_DAYS + 1), "/srv/x", "claude", "",
                  [Item("open:x", "Too old.", "session:ancient", "t", None)])
    assert "Too old." not in [i.text for i in openitems.shown_to(new, all_ + [old], set(), set())]
    assert openitems.shown_to(Session("s", "t", None, "/srv/x", "claude", ""), all_, set(), set()) == []


def test_the_prompt_carries_the_note_and_each_item_with_its_id():
    all_ = sessions()
    new = next(s for s in all_ if s.source == "session:new")
    shown = openitems.shown_to(new, all_, set(), set())
    text = openitems.prompt(new, shown)
    assert "## Done\n- Pushed everything." in text and "## Still open\n- A new thing to do." in text and "## Where" not in text
    assert f"[{shown[0].id}] 2026-11-04, from \"Session: session:same\": First." in text
    assert '<session date="2026-11-10" folder="/srv/x">' in text


def test_code_accepts_only_closures_of_shown_items_with_a_reason_and_a_real_quote():
    all_ = sessions()
    new = next(s for s in all_ if s.source == "session:new")
    shown = openitems.shown_to(new, all_, set(), {"session:near"})
    first, second, related = (i.id for i in shown)
    reply = answer(
        (first, "done", "The session pushed everything to GitHub."),
        (first, "done", "Said twice: only the first one counts."),
        ("open:000000000000", "done", "An id that was never shown."),
        (second, "finished", "A way of closing that does not exist."),
        (related, "dropped", "ok"),                                                 # no real reason
        (related, "done", "The note is said to show this.", "Deployed it to production."),      # words the note does not have
        (second, "carried", "The note lists a thing again as still open.", "- A new thing to do."),
    )
    seen = []

    def ask(system, text, schema):
        seen.append((system, text, schema))
        return reply if schema is openitems.SCHEMA else agree(first, second)

    out = openitems.decide(new, shown, ask)
    assert [(c.item.text, c.how, c.quote) for c in out] == [("First.", "done", "Pushed everything."), ("Second.", "carried", "- A new thing to do.")]
    (system, text, schema), (review_system, review_text, _) = seen
    assert schema is openitems.SCHEMA and first in text and "unfinished work" in system
    assert "Be strict" in review_system and f"[{first}] (done) First." in review_text and related not in review_text

    # an id written back without its prefix, or in brackets, is still the item that was shown
    loose = answer((first[5:], "done", "The session pushed everything to GitHub."))
    assert [c.item.id for c in openitems.decide(new, shown, asker(loose, agree(f"[{first[5:]}]")))] == [first]

    # the second look can take a closure back, and is not asked when nothing was proposed
    assert [c.item.text for c in openitems.decide(new, shown, asker(reply, agree(second)))] == ["Second."]
    calls = []
    assert openitems.decide(new, shown, lambda system, text, schema: calls.append(schema) or answer()) == []
    assert calls == [openitems.SCHEMA]

    leak = answer((first, "done", "Done with the token ghp_" + "a1B2" * 9))
    assert openitems.decide(new, shown, asker(leak)) == []
    bare = Session("session:bare", "t", new.when, "/srv/x", "claude", note(still=()))      # lists nothing itself
    assert openitems.decide(bare, shown, asker(answer((first, "carried", "Listed again in this note.", "Built the thing.")))) == []
    many = [Item(f"open:{n:012d}", f"Item {n}.", "session:same", "t", None) for n in range(12)]
    full = answer(*[(i.id, "done", "The session finished this one too.") for i in many])
    assert len(openitems.decide(new, many, asker(full))) == openitems.MAX_CLOSE
    for broken in ("not json", '{"other": []}', "[]"):
        with pytest.raises(openitems.Declined):
            openitems.decide(new, shown, lambda *a, b=broken: b)
    with pytest.raises(openitems.Declined):
        openitems.decide(new, shown, asker(reply, "not json"))


def test_a_quote_must_be_in_the_note_whatever_the_markup_around_it():
    n = Session("s", "t", None, None, "claude", "## Done\n- Added `Apple TV` Oct 14 payment ($14.99)\n  to Airtable.\n- Pushed.")
    assert openitems.quoted(n, "Added Apple TV Oct 14 payment ($14.99) to Airtable.")
    assert openitems.quoted(n, "- added **apple tv** oct 14 payment")
    assert not openitems.quoted(n, "Verified the Apple TV renewal on Nov 14")
    assert not openitems.quoted(n, "Pushed.")                                          # too short to show anything


def test_settle_pending_goes_oldest_first_and_looks_at_each_note_once():
    data = (rows("session:a", 4, note(still=("Push it.", "Renew the token.")))
            + rows("session:b", 10, note(done="- Pushed it to GitHub.", still=("Renew the token.",)))
            + rows("session:c", 12, note(done="- Renewed the token.", still=())))
    store, asked, lines = FakeStore(), [], []
    push, renew_a = openitems.item_id("session:a", "Push it."), openitems.item_id("session:a", "Renew the token.")
    renew_b = openitems.item_id("session:b", "Renew the token.")

    def ask(system, text, schema):
        if schema is openitems.REVIEW_SCHEMA:
            return agree(push, renew_a, renew_b)
        asked.append(text)
        if "Pushed it to GitHub." in text:
            return answer((push, "done", "The session pushed it to GitHub.", "Pushed it to GitHub."),
                          (renew_a, "carried", "Listed again as still open here.", "- Renew the token."))
        return answer((renew_b, "done", "The session renewed the token.", "Renewed the token."))

    since = NOW - timedelta(days=30)
    kw = dict(now=NOW, load=lambda s, d: data, near=lambda s, n: set())
    counts = openitems.settle_pending(None, store, ask, since, lines.append, **kw)
    assert counts == {"asked": 2, "closed": 3, "reworded": 0, "nothing": 1, "failed": 0, "chars": counts["chars"]} and counts["chars"] > 500
    assert store.closures[push]["by"] == "session:b" and store.closures[renew_a]["how"] == "carried"
    assert store.closures[renew_b] == {"_id": renew_b, "text": "Renew the token.", "source": "session:b", "how": "done",
                                       "why": "The session renewed the token.", "by": "session:c"}
    assert renew_a not in asked[1] and renew_b in asked[1]           # c is not shown what b already closed
    assert set(store.marks) == {"session:a", "session:b", "session:c"}
    assert lines == ["  closed   2 open item(s): session:b", "  closed   1 open item(s): session:c"]

    again = openitems.settle_pending(None, store, ask, since, **kw)
    assert (again["asked"], again["nothing"]) == (0, 0) and len(asked) == 2

    # a note rewritten when its session went on is looked at again
    data[:] = [r for r in data if r["source"] != "session:c"] + rows("session:c", 12, note(done="- Renewed the token and more.", still=()))
    assert openitems.settle_pending(None, store, lambda *a: answer(), since, **kw)["nothing"] == 1   # nothing left open before it


def test_a_dry_run_and_a_failed_call_write_nothing():
    data = rows("session:a", 4, note(still=("Push it.",))) + rows("session:b", 10, note(done="- Pushed it.", still=()))
    since = NOW - timedelta(days=30)
    kw = dict(now=NOW, load=lambda s, d: data, near=lambda s, n: set())
    store = FakeStore()
    counts = openitems.settle_pending(None, store, None, since, **kw)
    assert (counts["asked"], counts["nothing"], counts["closed"]) == (1, 1, 0) and counts["chars"] > 0
    assert store.marks == {} and store.closures == {}

    lines = []
    counts = openitems.settle_pending(None, store, lambda *a: "sorry", since, lines.append, **kw)
    assert counts["failed"] == 1 and "session:b" not in store.marks and "not settled" in lines[0]
    fresh = FakeStore()
    assert openitems.settle_pending(None, fresh, lambda *a: answer(), since, limit=1, **kw)["asked"] == 0      # only session:a
    assert set(fresh.marks) == {"session:a"}


def test_likeness_counts_light_edits_and_reordering_but_not_a_different_item():
    assert openitems.likeness("Nothing is pushed.", "nothing is pushed") == 1.0
    assert openitems.likeness("recall commit `d8ad95e` is not pushed.", "Commit `d8ad95e` in recall is not pushed yet.") >= openitems.SIMILAR
    assert openitems.likeness("The gitlens API key expires Dec 4.", "The gitlens API key expires on Dec 4.") >= openitems.SIMILAR
    assert openitems.likeness("Nothing is pushed.", "The token needs renewing.") < openitems.SIMILAR
    assert openitems.likeness("Push the recall branch.", "Push the ledger branch and deploy it to production.") < openitems.SIMILAR
    assert openitems.likeness("", "anything") == 0.0


def test_a_closure_follows_its_item_when_the_note_rewords_it():
    first = rows("session:a", 4, note(still=("recall commit `d8ad95e` is not pushed.", "The token needs renewing.")))
    data = list(first)
    since = NOW - timedelta(days=30)
    kw = dict(now=NOW, load=lambda s, d: data, near=lambda s, n: set())
    store = FakeStore()
    old = openitems.read_notes(first)[0].items[0]
    store.close(old, "done", "Pushed by hand.", "hand", NOW)

    # the note is rewritten: one item reworded, one new item that reads like nothing closed
    data[:] = rows("session:a", 4, note(still=("Commit `d8ad95e` in recall is not pushed yet.", "The token needs renewing.",
                                              "Ask about the invoice.")))
    lines = []
    dry = openitems.settle_pending(None, store, None, since, lines.append, **kw)
    assert dry["reworded"] == 1 and "carried_to" not in store.closures[old.id] and len(store.closures) == 1   # a dry run writes nothing

    counts = openitems.settle_pending(None, store, lambda *a: answer(), since, lines.append, **kw)
    new = openitems.item_id("session:a", "Commit `d8ad95e` in recall is not pushed yet.")
    assert counts["reworded"] == 1
    assert store.closures[new]["how"] == "done" and store.closures[new]["why"] == "Pushed by hand."
    assert store.closures[new]["carried_from"] == old.id and store.closures[old.id]["carried_to"] == new
    assert set(store.closures) == {old.id, new}                     # the token and the invoice stay open
    assert any("kept closed after a rewrite" in line for line in lines)

    # carried once: reopening the new item does not bring the closure back from the old one
    del store.closures[new]
    assert openitems.settle_pending(None, store, lambda *a: answer(), since, **kw)["reworded"] == 0


def test_a_closure_goes_to_the_closest_wording_only_and_never_across_notes():
    a = openitems.read_notes(rows("session:a", 4, note(still=("The gitlens API key expires Dec 4.",))))[0]
    store = FakeStore()
    store.close(a.items[0], "dropped", "No longer used.", "hand", NOW)
    b = openitems.read_notes(rows("session:b", 5, note(still=("The gitlens API key expires on Dec 4.",))))[0]
    assert openitems.pair_rewrites(b, store.orphans(["session:a", "session:b"]), set()) == []        # another note's item
    rewritten = openitems.read_notes(rows("session:a", 4, note(still=(
        "The gitlens key expires around Dec 4.", "The gitlens API key expires on Dec 4."))))[0]
    pairs = openitems.pair_rewrites(rewritten, store.orphans(["session:a"]), set())
    assert [i.text for _, i in pairs] == ["The gitlens API key expires on Dec 4."]
    closed = {pairs[0][1].id}
    assert openitems.pair_rewrites(rewritten, store.orphans(["session:a"]), closed)[0][1].text == "The gitlens key expires around Dec 4."


def test_closing_by_hand_needs_a_real_item_and_records_where_it_was_said():
    data = rows("session:a", 4, note(still=("Push it.", "Sign in on the phone.")))
    push = openitems.item_id("session:a", "Push it.")
    store = FakeStore()
    kw = dict(store=store, now=NOW, load=lambda s, d: data)
    assert openitems.find(None, push, NOW, kw["load"]).text == "Push it."
    assert openitems.find(None, "open:ffffffffffff", NOW, kw["load"]) is None

    item = openitems.close_by_hand(None, push, "done", "  Pushed it   this morning. ", "assistant", **kw)
    assert item.text == "Push it." and store.closures[push] == {"_id": push, "text": "Push it.", "source": "session:a", "how": "done", "why": "Pushed it this morning.", "by": "assistant"}
    sign = openitems.item_id("session:a", "Sign in on the phone.")
    openitems.close_by_hand(None, sign, "dropped", "", "app", **kw)
    assert store.closures[sign]["why"] == "" and store.closures[sign]["how"] == "dropped"

    with pytest.raises(LookupError):
        openitems.close_by_hand(None, "open:ffffffffffff", **kw)
    for bad in (dict(item="memory:0123456789ab"), dict(item=push, how="carried"), dict(item=push, why="x" * 301),
                dict(item=push, why="the token is ghp_" + "a1B2" * 9)):
        with pytest.raises(ValueError):
            openitems.close_by_hand(None, **bad, **kw)


def test_many_items_close_with_one_reading_and_an_unknown_id_does_not_stop_the_rest():
    data = rows("session:a", 4, note(still=("Push it.", "Sign in on the phone.", "Check the link.")))
    push, sign, link = (openitems.item_id("session:a", t) for t in ("Push it.", "Sign in on the phone.", "Check the link."))
    unknown, store, reads = "open:ffffffffffff", FakeStore(), []
    kw = dict(store=store, now=NOW, load=lambda s, d: reads.append(d) or data)
    store.closures[link] = {"_id": link, "by": "session:b"}

    done = openitems.close_many(None, [push, sign, push, link, unknown], "dropped", " Out of   date. ", "app", **kw)
    assert [i.id for i in done.closed] == [push, sign] and done.already == [link] and done.missing == [unknown]
    assert len(reads) == 1
    assert store.closures[push]["how"] == "dropped" and store.closures[sign]["why"] == "Out of date."
    assert store.closures[link] == {"_id": link, "by": "session:b"}      # what a session settled stays as it was

    for bad in (dict(ids=[push, "memory:0123456789ab"]), dict(ids=[push, 3]), dict(ids=[push], how="carried"), dict(ids=[push], why="x" * 301)):
        with pytest.raises(ValueError):
            openitems.close_many(None, **bad, **kw)


def test_an_item_a_session_closes_during_a_bulk_close_keeps_that_closure():
    data = rows("session:a", 4, note(still=("Push it.", "Sign in on the phone.")))
    push, sign = (openitems.item_id("session:a", t) for t in ("Push it.", "Sign in on the phone."))
    settled = {"_id": sign, "by": "session:b"}

    class Racing(FakeStore):
        def closed(self, ids):
            before = super().closed(ids)
            self.closures[sign] = settled       # a session settles it right after this read
            return before

    store = Racing()
    done = openitems.close_many(None, [push, sign], "dropped", "", "app", store=store, now=NOW, load=lambda s, d: data)
    assert store.closures[sign] == settled
    assert [i.id for i in done.closed] == [push] and done.already == [sign]     # Undo reopens only `closed`


def test_the_store_never_replaces_a_closure_when_closing_many():
    kept = {"_id": "open:0123456789ab", "kind": "closed", "how": "done", "closed_by": "session:b"}

    class Coll:
        """Applies each operation the way MongoDB does, for an upsert found by _id."""
        docs = {kept["_id"]: dict(kept)}

        def bulk_write(self, ops, ordered):
            added = {}
            for n, op in enumerate(ops):
                ident, change = op._filter["_id"], op._doc
                if ident not in self.docs:
                    self.docs[ident] = {"_id": ident, **change.get("$setOnInsert", change)}
                    added[n] = ident
                elif "$setOnInsert" not in change:
                    self.docs[ident] = change
            return type("R", (), {"upserted_ids": added})()

    store = object.__new__(openitems.Store)
    store.coll = Coll()
    old, new = (Item(i, "Push it.", "session:a", "A", NOW) for i in (kept["_id"], "open:ba9876543210"))
    assert store.close_many([old, new], "dropped", "", "app", NOW) == {new.id}
    assert store.coll.docs[old.id] == kept
    assert store.coll.docs[new.id] == openitems.Store._closure(new, "dropped", "", "app", NOW)


def test_the_store_writes_and_removes_many_closures_in_one_call():
    class Coll:
        def bulk_write(self, ops, ordered):
            self.ops = ops
            return type("R", (), {"upserted_ids": {}})()

        def delete_many(self, query):
            self.query = query
            return type("R", (), {"deleted_count": 2})()

    store = object.__new__(openitems.Store)
    store.coll = Coll()
    item = Item("open:0123456789ab", "Push it.", "session:a", "A", NOW)
    store.close_many([], "done", "", "app", NOW)
    assert not hasattr(store.coll, "ops")                # an empty write is refused by the database
    store.close_many([item], "done", "", "app", NOW)
    assert len(store.coll.ops) == 1
    assert store.reopen_many([]) == 0 and store.reopen_many([item.id]) == 2
    assert store.coll.query == {"_id": {"$in": [item.id]}, "kind": "closed"}      # never the marks or the kinds


def kinds_answer(**kinds):
    return json.dumps({"kinds": [{"id": i, "kind": k} for i, k in kinds.items()]})


def test_each_open_item_gets_one_kind_and_keeps_it():
    data = (rows("session:a", 4, note(still=("Sign in on the phone.", "Nothing is committed.", "The link was not verified.")))
            + rows("session:b", 10, note(still=("A refund is pending.",)))
            + rows("session:c", 11, note(still=())))
    ids = {text: openitems.item_id(source, text) for source, text in (
        ("session:a", "Sign in on the phone."), ("session:a", "Nothing is committed."), ("session:a", "The link was not verified."),
        ("session:b", "A refund is pending."))}
    store, asked = FakeStore(), []

    def ask(system, text, schema):
        asked.append(text)
        assert schema is openitems.KIND_SCHEMA and "need them" in system
        if "Sign in" in text:        # one id comes back bare, one item is left out, one kind does not exist
            return json.dumps({"kinds": [{"id": ids["Sign in on the phone."][5:], "kind": "step"},
                                         {"id": ids["The link was not verified."], "kind": "caveat"}]})
        return kinds_answer(**{ids["A refund is pending."]: "waiting"})

    since = NOW - timedelta(days=30)
    kw = dict(now=NOW, load=lambda s, d: data)
    counts = openitems.classify_pending(None, store, ask, since, **kw)
    assert (counts["asked"], counts["items"], counts["failed"]) == (2, 4, 0) and counts["chars"] > 500
    assert store.sorted["session:a"] == {ids["Sign in on the phone."]: "step", ids["Nothing is committed."]: "other",
                                         ids["The link was not verified."]: "other"}
    assert store.sorted["session:b"] == {ids["A refund is pending."]: "waiting"} and "session:c" not in store.sorted
    assert f"[{ids['Sign in on the phone.']}] Sign in on the phone." in asked[0] and "## Done" not in asked[0]

    assert openitems.classify_pending(None, store, ask, since, **kw)["asked"] == 0 and len(asked) == 2      # nothing new

    # the note is rewritten with one more item: only that one is asked about, the rest keep their kind
    data[:] = [r for r in data if r["source"] != "session:b"] + rows("session:b", 10, note(still=("A refund is pending.", "Add a second card.")))
    new = openitems.item_id("session:b", "Add a second card.")
    counts = openitems.classify_pending(None, store, lambda *a: kinds_answer(**{new: "idea"}), since, **kw)
    assert (counts["asked"], counts["items"]) == (1, 1)
    assert store.sorted["session:b"] == {ids["A refund is pending."]: "waiting", new: "idea"}


def test_sorting_skips_closed_items_and_a_dry_run_or_a_bad_answer_writes_nothing():
    data = rows("session:a", 4, note(still=("Push it.", "Sign in on the phone.")))
    push = openitems.item_id("session:a", "Push it.")
    since = NOW - timedelta(days=30)
    kw = dict(now=NOW, load=lambda s, d: data)
    store = FakeStore()
    store.closures[push] = {"text": "Push it."}
    dry = openitems.classify_pending(None, store, None, since, **kw)
    assert (dry["asked"], dry["items"]) == (1, 1) and store.sorted == {}
    lines = []
    bad = openitems.classify_pending(None, store, lambda *a: "sorry", since, lines.append, **kw)
    assert (bad["failed"], bad["items"]) == (1, 0) and store.sorted == {} and "not sorted" in lines[0]


def test_steps_come_first_and_only_caveats_and_ideas_age_out():
    pairs = [("a", "caveat"), ("b", "step"), ("c", "unsorted"), ("d", "idea"), ("e", "todo"), ("f", "waiting")]
    kinds = {"a": "check", "b": "step", "d": "idea", "e": "todo", "f": "waiting"}
    assert [i for i, _ in openitems.order(pairs, kinds)] == ["b", "e", "f", "c", "a", "d"]
    old, new = NOW - timedelta(days=openitems.AGE_DAYS, hours=1), NOW - timedelta(days=openitems.AGE_DAYS - 1)
    assert openitems.aged_out("check", old, NOW) and openitems.aged_out("idea", old, NOW)
    assert not openitems.aged_out("check", new, NOW) and not openitems.aged_out("step", old, NOW)
    assert not openitems.aged_out("other", old, NOW) and not openitems.aged_out("check", None, NOW)
