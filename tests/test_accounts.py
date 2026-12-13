"""Accounts: another sign-in gets a recall of its own, and nothing of the owner's."""

import threading
import time
from datetime import datetime, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient
from typer.testing import CliRunner

from recall import accounts, api, cli, config, db, mcp_server, online, rooms

URL = "https://recall.example/mcp"
ISSUER = "https://auth.example/v1/apps/P123"
OWNER_ID, MEMBER_ID = "U-owner", "U-friend"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ENV = {"RECALL_ONLINE_URL": URL, "RECALL_ONLINE_ISSUER": ISSUER, "RECALL_ONLINE_SUBJECTS": OWNER_ID}
OWNER = config.Settings(mongodb_uri="mongodb://x", voyage_api_key="v", db_name="recall", read_dbs=("hermes",))
MEMBER = accounts.Account(MEMBER_ID, accounts.database_for(MEMBER_ID), "a friend")


def token(sub=MEMBER_ID, **changes):
    claims = {"iss": ISSUER, "aud": URL, "sub": sub, "exp": int(time.time()) + 600,
              "scope": " ".join(online.SCOPES), "azp": "client-1"} | changes
    return jwt.encode(claims, KEY, algorithm="RS256")


def member_access(scopes=online.SCOPES):
    return AccessToken(token="t", client_id="c", scopes=list(scopes), subject=MEMBER_ID,
                       claims={"iss": ISSUER, "member": MEMBER.database})


def owner_access():
    return AccessToken(token="t", client_id="c", scopes=list(online.SCOPES), subject=OWNER_ID, claims={"iss": ISSUER})


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setattr(mcp_server, "_owner_settings", lambda: OWNER)
    monkeypatch.setattr(accounts, "find", lambda o, s: MEMBER if s == MEMBER_ID else None)
    return OWNER


# ----- who an account is ---------------------------------------------------------------

def test_each_sign_in_gets_its_own_database_and_none_of_the_owners():
    assert MEMBER.database.startswith(accounts.PREFIX) and len(MEMBER.database) == len(accounts.PREFIX) + 12
    assert accounts.database_for(MEMBER_ID) == MEMBER.database != accounts.database_for("U-other")
    mine = accounts.settings_for(OWNER, MEMBER)
    assert (mine.db_name, mine.read_dbs) == (MEMBER.database, ())      # not even the owner's read-only databases
    assert (mine.mongodb_uri, mine.voyage_api_key) == (OWNER.mongodb_uri, OWNER.voyage_api_key)


def test_adding_refuses_nothing_and_the_owners_own_database():
    with pytest.raises(ValueError, match="user id"):
        accounts.add(OWNER, "  ")
    with pytest.raises(ValueError, match="owner"):
        accounts.add(OWNER, "recall")


class Registry:
    """Enough of a collection for the registry and the call counts."""

    def __init__(self, rows=()):
        self.rows = [dict(r) for r in rows]

    def _match(self, row, query):
        return all(row.get(k) == v for k, v in query.items())

    def find_one(self, query, projection=None):
        return next((dict(r) for r in self.rows if self._match(r, query)), None)

    def update_one(self, query, update, upsert=False):
        row = next((r for r in self.rows if self._match(r, query)), None)
        if row is None and upsert:
            row = dict(query) | update.get("$setOnInsert", {})
            self.rows.append(row)
        if row is not None:
            for k, v in update.get("$inc", {}).items():
                row[k] = row.get(k, 0) + v

    def find_one_and_update(self, query, update, upsert=False, return_document=None):
        self.update_one(query, update, upsert)
        return self.find_one(query)

    def delete_many(self, query):
        self.rows = [r for r in self.rows if not self._match(r, query)]


def test_adding_registers_once_and_indexes_the_new_database(monkeypatch):
    registry = Registry()
    indexed = []
    monkeypatch.setattr(db, "accounts", lambda s: registry)
    monkeypatch.setattr(accounts, "find", lambda o, s: (lambda r: r and accounts.Account(r["subject"], r["database"], r.get("note")))(registry.find_one({"subject": s})))
    monkeypatch.setattr(db, "ensure_indexes", lambda s: indexed.append(s.db_name) or "indexes ok")
    account, report = accounts.add(OWNER, MEMBER_ID, "a friend")
    assert (account, report) == (MEMBER, "indexes ok") and indexed == [MEMBER.database]
    again, _ = accounts.add(OWNER, MEMBER_ID, "another note")
    assert again == MEMBER and len(registry.rows) == 1


def test_removing_drops_only_a_members_database(monkeypatch):
    dropped = []
    registry, usage = Registry([{"subject": MEMBER_ID, "database": MEMBER.database}]), Registry([{"subject": MEMBER_ID, "day": "x"}])
    monkeypatch.setattr(db, "accounts", lambda s: registry)
    monkeypatch.setattr(db, "usage", lambda s: usage)
    monkeypatch.setattr(db, "client", lambda s: type("C", (), {"drop_database": lambda self, name: dropped.append(name)})())
    monkeypatch.setattr(accounts, "find", lambda o, s: MEMBER if s == MEMBER_ID else None)
    monkeypatch.setattr(accounts, "listing", lambda o: [{"subject": MEMBER_ID, "database": MEMBER.database},
                                                       {"subject": "U-b", "database": "recall_u_bbbbbbbbbbbb"}])
    cleaned = []
    monkeypatch.setattr(rooms, "forget_account", lambda o, gone, others: cleaned.append((gone, others)))
    assert accounts.remove(OWNER, "U-nobody") is None and dropped == []
    assert accounts.remove(OWNER, MEMBER_ID) == MEMBER
    assert dropped == [MEMBER.database] and registry.rows == [] and usage.rows == []
    assert cleaned == [(MEMBER.database, ["recall_u_bbbbbbbbbbbb"])]      # out of every room it had joined
    monkeypatch.setattr(accounts, "find", lambda o, s: accounts.Account(s, "recall"))
    with pytest.raises(ValueError, match="not a member"):
        accounts.remove(OWNER, "U-odd")


def test_a_daily_limit_counts_calls_and_stops_at_it(monkeypatch):
    usage = Registry()
    monkeypatch.setattr(db, "usage", lambda s: usage)
    day = datetime(2026, 12, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(accounts, "DAILY_CALLS", 0)
    assert all(accounts.count_call(OWNER, MEMBER_ID, day) for _ in range(5)) and usage.rows == []   # off by default
    monkeypatch.setattr(accounts, "DAILY_CALLS", 2)
    assert [accounts.count_call(OWNER, MEMBER_ID, day) for _ in range(3)] == [True, True, False]
    assert usage.rows == [{"subject": MEMBER_ID, "day": "2026-12-12", "calls": 2}]
    assert accounts.count_call(OWNER, MEMBER_ID, datetime(2026, 12, 13, tzinfo=timezone.utc))      # a new day


# ----- signing in ----------------------------------------------------------------------

def verifier(members=None):
    return online.JwtVerifier(online.load_settings(ENV), key_for=lambda _t: KEY.public_key(),
                              members=members or (lambda s: MEMBER if s == MEMBER_ID else None))


def test_an_added_account_signs_in_as_a_member_and_a_stranger_does_not():
    member = verifier().check(token())
    assert member.subject == MEMBER_ID and online.member_of(member) == MEMBER.database
    owner = verifier().check(token(sub=OWNER_ID))
    assert owner.subject == OWNER_ID and online.member_of(owner) is None
    assert verifier().check(token(sub="U-stranger")) is None


def test_member_lookups_are_remembered_briefly_and_a_broken_registry_refuses(monkeypatch):
    asked = []
    monkeypatch.setattr(accounts, "find", lambda o, s: asked.append(s) or (MEMBER if s == MEMBER_ID else None))
    members = online.Members(owner=lambda: OWNER, ttl=60)
    assert members(MEMBER_ID) == MEMBER and members(MEMBER_ID) == MEMBER and members("U-x") is None
    assert asked == [MEMBER_ID, "U-x"]
    assert online.Members(owner=lambda: OWNER, ttl=0)(MEMBER_ID) == MEMBER and len(asked) == 3

    def down(o, s):
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(accounts, "find", down)
    assert online.Members(owner=lambda: OWNER)(MEMBER_ID) is None


# ----- what a member reaches ----------------------------------------------------------

def search(*_args, **_kwargs):
    """Stands in for the search tool: says which database it would read."""
    return mcp_server._settings().db_name


def test_a_members_tools_run_on_their_own_database(owner, monkeypatch):
    tool = online.guarded(search, mcp_server.READ_SCOPE)
    monkeypatch.setattr(online, "get_access_token", member_access)
    assert tool() == MEMBER.database
    monkeypatch.setattr(online, "get_access_token", owner_access)
    assert tool() == "recall"
    assert mcp_server._settings() is OWNER            # nothing is left behind after a member's call


def test_a_member_gets_only_the_memory_tools(owner, monkeypatch):
    monkeypatch.setattr(online, "get_access_token", member_access)
    for fn, scope, _ in mcp_server.TOOLS:
        if scope is None:
            continue
        if fn.__name__ in online.MEMBER_TOOLS:
            continue
        with pytest.raises(ToolError, match="your own recall"):
            online.guarded(fn, scope)()
    names = {fn.__name__ for fn, _, _ in mcp_server.TOOLS + mcp_server.PROMPTS + mcp_server.RESOURCES}
    assert online.MEMBER_TOOLS <= names
    for owners in ("profile", "catch_up", "open_items", "recent_events", "metrics_summary", "vault_get", "vault_list"):
        assert owners not in online.MEMBER_TOOLS


def test_a_member_over_the_limit_is_told_so(owner, monkeypatch):
    monkeypatch.setattr(online, "get_access_token", member_access)
    monkeypatch.setattr(accounts, "count_call", lambda o, s: False)
    with pytest.raises(ToolError, match="today's calls"):
        online.guarded(search, mcp_server.READ_SCOPE)()


def test_owner_and_member_calls_at_the_same_time_stay_apart(owner, monkeypatch):
    """Each call sees its own database even while the other is running."""
    gate = threading.Barrier(2)
    seen = {}

    def search(who):
        gate.wait(timeout=5)          # both calls are inside their tools at once
        seen[who] = mcp_server._settings().db_name
        return "ok"

    tool = online.guarded(search, mcp_server.READ_SCOPE)
    whose = threading.local()
    monkeypatch.setattr(online, "get_access_token", lambda: whose.access)

    def call(who, access):
        whose.access = access
        tool(who)

    threads = [threading.Thread(target=call, args=("member", member_access())),
               threading.Thread(target=call, args=("owner", owner_access()))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert seen == {"member": MEMBER.database, "owner": "recall"}


# ----- the app's API and /serve ------------------------------------------------------

@pytest.fixture
def http(owner):
    settings = online.load_settings(ENV)
    app = online.build(settings, verifier()).streamable_http_app(streamable_http_path=settings.path)
    with TestClient(app, base_url=settings.public_origin) as client:
        yield client


def bearer(sub=MEMBER_ID):
    return {"Authorization": f"Bearer {token(sub=sub)}"}


def test_a_member_uses_the_apps_memory_routes_on_their_own_database(http, monkeypatch):
    monkeypatch.setattr(api, "do_status", lambda: {"database": mcp_server._settings().db_name})
    monkeypatch.setattr(api, "do_search", lambda q, *rest: {"database": mcp_server._settings().db_name, "hits": []})
    assert http.get("/api/v1/me", headers=bearer()).json()["role"] == "member"
    assert http.get("/api/v1/me", headers=bearer(OWNER_ID)).json()["role"] == "owner"
    assert http.get("/api/v1/status", headers=bearer()).json() == {"database": MEMBER.database}
    assert http.post("/api/v1/search", json={"q": "x"}, headers=bearer()).json()["database"] == MEMBER.database
    assert http.get("/api/v1/status", headers=bearer(OWNER_ID)).json() == {"database": "recall"}


@pytest.mark.parametrize("path", ["/api/v1/events", "/api/v1/events/counts", "/api/v1/profile", "/api/v1/open",
                                  "/api/v1/open/closed"])
def test_the_owners_routes_are_closed_to_a_member(http, path):
    resp = http.get(path, headers=bearer())
    assert resp.status_code == 403 and "owner" in resp.json()["error"]


def test_a_member_can_delete_their_own_account_and_the_owner_cannot(http, monkeypatch):
    gone = []
    monkeypatch.setattr(accounts, "remove", lambda o, s: gone.append((o, s)) or MEMBER)
    assert http.request("DELETE", "/api/v1/me", json={}, headers=bearer()).status_code == 400
    resp = http.request("DELETE", "/api/v1/me", json={"confirm": "DELETE"}, headers=bearer())
    assert resp.status_code == 200 and resp.json() == {"deleted": True} and gone == [(OWNER, MEMBER_ID)]
    assert http.request("DELETE", "/api/v1/me", json={"confirm": "DELETE"}, headers=bearer(OWNER_ID)).status_code == 403
    assert len(gone) == 1


def test_serve_is_only_for_the_owner(http):
    resp = http.post("/serve", json={"op": "context", "query": "x"}, headers=bearer())
    assert resp.status_code == 403


# ----- the command ---------------------------------------------------------------------

def test_the_command_lists_adds_and_removes_only_with_yes(monkeypatch):
    monkeypatch.setattr(config, "load", lambda: OWNER)
    monkeypatch.setattr(accounts, "listing", lambda o: [])
    monkeypatch.setattr(accounts, "add", lambda o, s, n: (accounts.Account(s, accounts.database_for(s), n), "indexes ok"))
    removed = []
    monkeypatch.setattr(accounts, "remove", lambda o, s: removed.append(s) or MEMBER)
    run = CliRunner().invoke
    assert "no accounts yet" in run(cli.app, ["accounts"]).output
    assert MEMBER.database in run(cli.app, ["accounts", "--add", MEMBER_ID]).output
    refused = run(cli.app, ["accounts", "--remove", MEMBER_ID])
    assert refused.exit_code != 0 and removed == []
    assert "dropped" in run(cli.app, ["accounts", "--remove", MEMBER_ID, "--yes"]).output and removed == [MEMBER_ID]
