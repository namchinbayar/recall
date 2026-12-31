"""Rooms shared between accounts: invite codes, joining, working in a joined room, leaving and removal."""

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from recall import accounts, config, db, rooms
from recall.agent import tools

OWNER = config.Settings(mongodb_uri="mongodb://x", voyage_api_key="v", db_name="recall")
FRIEND = accounts.Account("U-friend", accounts.database_for("U-friend"), "a friend")
OTHER = accounts.Account("U-other", accounts.database_for("U-other"))
NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)


def at(database):
    return dataclasses.replace(OWNER, db_name=database, read_dbs=())


def get(row, key):
    for part in key.split("."):
        if isinstance(row, list):
            return [get(r, part) for r in row]
        row = row.get(part) if isinstance(row, dict) else None
    return row


def matches(row, query):
    for key, want in query.items():
        have = get(row, key)
        if isinstance(want, dict) and "$exists" in want:
            if (have is not None) != want["$exists"]:
                return False
        elif isinstance(have, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


class Result:
    def __init__(self, n):
        self.modified_count = n


class Cursor(list):
    def sort(self, key, direction):
        return sorted(self, key=lambda r: r[key])


class Coll:
    def __init__(self):
        self.rows = []

    def find_one(self, query, projection=None):
        return next((dict(r) for r in self.rows if matches(r, query)), None)

    def find(self, query=None, projection=None):
        return Cursor(dict(r) for r in self.rows if matches(r, query or {}))

    def insert_one(self, row):
        self.rows.append(dict(row))

    def _apply(self, row, update):
        for k, v in update.get("$set", {}).items():
            row[k] = v
        for k, v in update.get("$push", {}).items():
            row.setdefault(k, []).append(v)
        for k, v in update.get("$pull", {}).items():
            row[k] = [x for x in row.get(k, []) if not matches(x, v)]

    def update_one(self, query, update):
        row = next((r for r in self.rows if matches(r, query)), None)
        if row is None:
            return Result(0)
        before = repr(row)
        self._apply(row, update)
        return Result(int(repr(row) != before))

    def update_many(self, query, update):
        for row in [r for r in self.rows if matches(r, query)]:
            self._apply(row, update)

    def delete_one(self, query):
        row = next((r for r in self.rows if matches(r, query)), None)
        if row:
            self.rows.remove(row)

    def delete_many(self, query):
        self.rows = [r for r in self.rows if not matches(r, query)]

    def count_documents(self, query):
        return sum(1 for r in self.rows if matches(r, query))


@pytest.fixture
def cluster(monkeypatch):
    """Every database's collections, in memory."""
    store = {}

    def coll(name):
        return lambda settings: store.setdefault((settings.db_name, name), Coll())

    for name in ("rooms", "room_invites", "chunks", "accounts"):
        monkeypatch.setattr(db, name, coll(name))
    db.accounts(OWNER).insert_one({"subject": FRIEND.subject, "database": FRIEND.database, "note": FRIEND.note})
    db.accounts(OWNER).insert_one({"subject": OTHER.subject, "database": OTHER.database})
    rooms.create(OWNER, "claude", "what Claude sessions share")
    return store


def test_an_invite_lets_one_account_join_once(cluster):
    code, expires = rooms.invite(OWNER, OWNER, "claude", now=NOW)
    assert code.startswith("rinv_") and expires == NOW + timedelta(days=7)
    stored = db.room_invites(OWNER).rows[0]
    assert code not in str(stored) and stored["hash"] == rooms._hash(code)       # only the hash is kept
    assert rooms.join(at(FRIEND.database), OWNER, code, now=NOW) == "claude"
    with pytest.raises(ValueError, match="used"):
        rooms.join(at(OTHER.database), OWNER, code, now=NOW)
    assert [m["database"] for m in db.rooms(OWNER).find_one({"name": "claude"})["members"]] == [FRIEND.database]


def test_an_old_or_wrong_code_and_ones_own_room_are_refused(cluster):
    code, _ = rooms.invite(OWNER, OWNER, "claude", now=NOW)
    with pytest.raises(ValueError, match="expired"):
        rooms.join(at(FRIEND.database), OWNER, code, now=NOW + timedelta(days=8))
    with pytest.raises(ValueError, match="rinv_"):
        rooms.join(at(FRIEND.database), OWNER, "hello", now=NOW)
    with pytest.raises(ValueError, match="already yours"):
        rooms.join(OWNER, OWNER, code, now=NOW)
    with pytest.raises(ValueError, match="no room"):
        rooms.invite(OWNER, OWNER, "nowhere")


def test_a_taken_name_is_refused_before_the_code_is_spent(cluster):
    friend = at(FRIEND.database)
    rooms.create(friend, "claude")
    code, _ = rooms.invite(OWNER, OWNER, "claude", now=NOW)
    with pytest.raises(ValueError, match="as_name"):
        rooms.join(friend, OWNER, code, now=NOW)
    assert rooms.join(friend, OWNER, code, as_name="bayar-claude", now=NOW) == "bayar-claude"
    assert rooms.place(friend, "bayar-claude") == (at(OWNER.db_name), "claude")
    assert rooms.place(friend, "claude") == (friend, "claude")          # its own room stays its own


def test_only_the_host_invites_and_sees_members(cluster):
    friend = at(FRIEND.database)
    rooms.join(friend, OWNER, rooms.invite(OWNER, OWNER, "claude", now=NOW)[0], now=NOW)
    with pytest.raises(ValueError, match="only the account that made it"):
        rooms.invite(friend, OWNER, "claude")
    with pytest.raises(ValueError, match="host"):
        rooms.members(friend, OWNER, "claude")
    assert [m["who"] for m in rooms.members(OWNER, OWNER, "claude")] == ["U-friend (a friend)"]


def test_a_member_works_in_the_hosts_room_and_nowhere_else_of_the_hosts(cluster, monkeypatch):
    friend = at(FRIEND.database)
    rooms.join(friend, OWNER, rooms.invite(OWNER, OWNER, "claude", now=NOW)[0], now=NOW)
    seen = []
    monkeypatch.setattr(tools.memory, "recent", lambda s, limit, room=None, tag=None, category=None: seen.append((s.db_name, room)) or [])
    monkeypatch.setattr(tools.search, "search", lambda s, q, **kw: seen.append((s.db_name, kw["tags"])) or [])
    tools.run(friend, "list_memories", {"room": "claude"})
    tools.run(friend, "search_knowledge", {"query": "x", "room": "claude"})
    tools.run(friend, "list_memories", {})
    assert seen == [("recall", "claude"), ("recall", ["room:claude"]), (FRIEND.database, None)]


def test_leaving_or_being_removed_ends_access_at_once(cluster):
    friend, other = at(FRIEND.database), at(OTHER.database)
    for who in (friend, other):
        rooms.join(who, OWNER, rooms.invite(OWNER, OWNER, "claude", now=NOW)[0], now=NOW)
    assert rooms.remove_member(OWNER, OWNER, "claude", "U-friend")
    content, is_error = tools.run(friend, "list_memories", {"room": "claude"})
    assert is_error and "no longer shared" in content
    assert rooms.leave(friend, "claude") and rooms.listing(friend) == []
    assert rooms.leave(other, "claude")
    assert db.rooms(OWNER).find_one({"name": "claude"})["members"] == []
    assert not rooms.leave(OWNER, "claude")                       # the host's own room is not left


def test_listing_says_what_is_shared_and_counts_on_the_host(cluster):
    friend = at(FRIEND.database)
    rooms.join(friend, OWNER, rooms.invite(OWNER, OWNER, "claude", now=NOW)[0], now=NOW)
    db.chunks(OWNER).insert_one({"tags": ["memory", "room", "room:claude"]})
    mine, theirs = rooms.listing(OWNER)[0], rooms.listing(friend)[0]
    assert (mine["memories"], mine["shared"], mine["members"]) == (1, False, 1)
    assert (theirs["memories"], theirs["shared"], theirs["members"]) == (1, True, 0)


def test_a_removed_account_leaves_no_trace_in_rooms(cluster):
    friend = at(FRIEND.database)
    rooms.create(friend, "notes")
    rooms.join(friend, OWNER, rooms.invite(OWNER, OWNER, "claude", now=NOW)[0], now=NOW)
    rooms.join(OWNER, OWNER, rooms.invite(friend, OWNER, "notes", now=NOW)[0], now=NOW)
    rooms.invite(friend, OWNER, "notes", now=NOW)
    rooms.forget_account(OWNER, FRIEND.database, [OTHER.database])
    assert db.rooms(OWNER).find_one({"name": "claude"})["members"] == []
    assert db.rooms(OWNER).find_one({"name": "notes"}) is None          # the link to its room is gone
    assert db.room_invites(OWNER).find_one({"database": FRIEND.database}) is None
