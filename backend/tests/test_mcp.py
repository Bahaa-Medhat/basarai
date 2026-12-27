from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app import mcp
from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app

client = TestClient(app)
ROOT = "https://testserver"


def test_mcp_discovery(monkeypatch):
    monkeypatch.setattr(settings, "MCP_ISSUER", ROOT)
    challenge = client.post("/mcp", json={})
    assert challenge.status_code == 401
    assert (
        f'resource_metadata="{ROOT}/.well-known/oauth-protected-resource/mcp"'
        in challenge.headers["www-authenticate"]
    )
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == ROOT + "/mcp"
    assert resource["authorization_servers"] == [ROOT]
    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == ROOT
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert set(metadata["scopes_supported"]) == {"read", "modify", "generate"}


CALLBACK = "http://127.0.0.1:4567/callback"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setattr(settings, "MCP_ISSUER", ROOT)
    monkeypatch.setattr(settings, "MCP_SIGNING_KEY", "x" * 48, raising=False)
    reg = client.post(
        "/oauth/register", json={"client_name": "Example", "redirect_uris": [CALLBACK]}
    )
    assert reg.status_code == 201
    params = {
        "client_id": reg.json()["client_id"],
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "state": "a&b",
        "resource": ROOT + "/mcp",
        "scope": "read modify generate",
        "code_challenge_method": "S256",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    }
    start = client.get("/oauth/authorize", params=params, follow_redirects=False)
    ticket = parse_qs(urlsplit(start.headers["location"]).query)["ticket"][0]
    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="a@example.org"
    )
    try:
        yield params, ticket
    finally:
        app.dependency_overrides.pop(get_current_user)


def test_decline_creates_no_connection(flow, connections):
    params, ticket = flow
    info = client.get("/oauth/consent", params={"ticket": ticket}).json()
    assert info == {
        "client_name": "Example",
        "redirect_uri": CALLBACK,
        "scopes": ["read", "modify", "generate"],
    }
    response = client.post("/oauth/consent", json={"ticket": ticket, "scopes": []})
    assert not connections
    assert parse_qs(urlsplit(response.json()["redirect"]).query) == {
        "error": ["access_denied"], "state": ["a&b"]
    }
    assert (
        client.get(
            "/oauth/authorize",
            params={**params, "redirect_uri": "https://other.example"},
        ).status_code
        == 400
    )


@pytest.fixture
def connections(monkeypatch):
    rows = {}

    class Table:
        def __init__(self):
            self.matches = list(rows.values())
            self.fields = None
            self.changes = {}

        def insert(self, row):
            if row["id"] in rows:
                raise APIError(
                    {"code": "23505", "message": "duplicate", "details": None, "hint": None}
                )
            rows[row["id"]] = {**row, "revoked_at": None, "created_at": "2026-12-23T00:00:00Z"}
            return self

        def select(self, fields):
            self.fields = [field.strip() for field in fields.split(",")]
            return self

        def eq(self, key, value):
            self.matches = [row for row in self.matches if row[key] == value]
            return self

        def is_(self, key, value):
            assert value == "null"
            return self.eq(key, None)

        def update(self, changes):
            self.changes = changes
            return self

        def execute(self):
            for row in self.matches:
                row.update(self.changes)
            return SimpleNamespace(data=[
                {key: row[key] for key in self.fields} if self.fields else row
                for row in self.matches
            ])

    monkeypatch.setattr(
        mcp,
        "get_service_client",
        lambda: SimpleNamespace(table=lambda name: Table()),
        raising=False,
    )
    return rows


def approve(flow, scope="generate"):
    params, ticket = flow
    response = client.post("/oauth/consent", json={"ticket": ticket, "scopes": [scope]})
    query = parse_qs(urlsplit(response.json()["redirect"]).query)
    return dict(
        grant_type="authorization_code",
        code=query["code"][0],
        code_verifier=VERIFIER,
        **{k: params[k] for k in ["client_id", "resource", "redirect_uri"]},
    )


def test_exchange(flow, connections):
    form = approve(flow)
    for key, bad in [
        ("code_verifier", "z" * 43),
        ("resource", "https://other.example/mcp"),
        ("redirect_uri", "https://other.example"),
    ]:
        response = client.post("/oauth/token", data={**form, key: bad})
        assert response.status_code == 400 and form["code"] not in response.text
        assert not connections
    result = client.post("/oauth/token", data=form)
    assert result.json()["scope"] == "generate"
    assert len(connections) == 1
    assert client.post("/oauth/token", data=form).status_code == 400


@pytest.fixture
def bearer(flow, connections):
    return client.post("/oauth/token", data=approve(flow)).json()["access_token"]


def rpc(token, method, params=None):
    return client.post(
        "/mcp",
        headers={"Authorization": "Bearer " + token},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def test_initialize_and_live_authorization(bearer, connections):
    init = rpc(
        bearer,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "agent", "version": "1"},
        },
    )
    assert init.json()["result"]["capabilities"]["tools"] == {}
    claims = jwt.decode(bearer, options={"verify_signature": False})
    for change in [{"iss": "other"}, {"aud": ROOT}, {"exp": 1}, {"sub": "other"}]:
        bad = jwt.encode(
            {**claims, **change}, settings.MCP_SIGNING_KEY, algorithm="HS256"
        )
        assert rpc(bad, "tools/list").status_code == 401
    next(iter(connections.values()))["revoked_at"] = "2026-01-01T00:00:00Z"
    assert rpc(bearer, "tools/list").status_code == 401


def test_independent_tool_grants(bearer, connections, request):
    calls = []

    def record(user_id, connection_id, arguments):
        calls.append((user_id, connection_id, arguments))
        return {"accepted": True}

    for scope in ("generate", "read", "modify"):
        request.addfinalizer(
            mcp.register_tool(
                "test_" + scope, scope, "Test", {"type": "object"}, record
            )
        )
    listed = rpc(bearer, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in listed if t["name"].startswith("test_")} == {
        "test_generate"
    }

    def call(scope, args):
        return rpc(
            bearer, "tools/call", {"name": "test_" + scope, "arguments": args}
        ).json()

    for scope in ("read", "modify"):
        assert "error" in call(scope, {})
    assert "error" in call("generate", {"user_id": "forged"})
    assert call("generate", {"brief": "x"})["result"]["structuredContent"] == {
        "accepted": True
    }
    next(iter(connections.values()))["scopes"] = ["read"]
    assert "error" in call("generate", {})
    assert calls == [("owner", next(iter(connections)), {"brief": "x"})]


def test_streamable_http_rejects_unknown_protocol_before_dispatch(bearer, request):
    calls = []
    request.addfinalizer(
        mcp.register_tool(
            "test_protocol",
            "generate",
            "Test",
            {"type": "object"},
            lambda *args: calls.append(args),
        )
    )
    response = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer " + bearer,
            "MCP-Protocol-Version": "unsupported",
        },
        json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "test_protocol"}
        },
    )
    assert response.status_code == 400
    assert not calls


ACCOUNT = "/me/agent-connections"


def connect_agent(params, name):
    registration = client.post(
        "/oauth/register", json={"client_name": name, "redirect_uris": [CALLBACK]}
    )
    params = {**params, "client_id": registration.json()["client_id"]}
    start = client.get("/oauth/authorize", params=params, follow_redirects=False)
    ticket = parse_qs(urlsplit(start.headers["location"]).query)["ticket"][0]
    return client.post("/oauth/token", data=approve((params, ticket))).json()["access_token"]


def test_account_lists_only_owned_agent_connections(flow, bearer):
    connect_agent(flow[0], "Codex")
    app.dependency_overrides[get_current_user] = lambda: User(
        id="other", email="b@example.org"
    )
    connect_agent(flow[0], "Claude")
    response = client.get(ACCOUNT)
    assert response.status_code == 200
    connection, = response.json()
    assert connection["client_name"] == "Claude"
    assert connection["scopes"] == ["generate"]
    assert connection["id"] and connection["created_at"]
    assert set(connection) == {"id", "client_name", "scopes", "created_at"}


def test_disconnect_blocks_only_selected_agent_and_hides_foreign_ids(flow, bearer):
    codex = connect_agent(flow[0], "Codex")
    owned = {row["client_name"]: row["id"] for row in client.get(ACCOUNT).json()}
    target = f"{ACCOUNT}/{owned['Codex']}"
    app.dependency_overrides[get_current_user] = lambda: User(
        id="other", email="b@example.org"
    )
    foreign = client.delete(target)
    missing = client.delete(f"{ACCOUNT}/00000000-0000-4000-8000-000000000000")
    assert foreign.status_code == missing.status_code == 204
    assert foreign.content == missing.content == b""
    assert rpc(codex, "tools/list").status_code == 200

    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="a@example.org"
    )
    assert client.delete(target).status_code == 204
    assert rpc(codex, "tools/list").status_code == 401
    assert rpc(bearer, "tools/list").status_code == 200
    assert [row["id"] for row in client.get(ACCOUNT).json()] == [owned["Example"]]


FIRST = "10000000-0000-4000-8000-000000000001"
SECOND = "10000000-0000-4000-8000-000000000002"
FOREIGN = "10000000-0000-4000-8000-000000000003"
STAMP = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def reader(flow, connections, monkeypatch):
    import socket

    from app.core import supabase

    connect = socket.socket.connect

    def reject_network(sock, address):
        # Windows asyncio uses loopback sockets for its event loop.
        if address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        pytest.fail("Brand reads must not contact providers or external services")

    monkeypatch.setattr(socket.socket, "connect", reject_network)

    token = client.post("/oauth/token", data=approve(flow, "read")).json()[
        "access_token"
    ]
    base = {
        "name": "Atlas",
        "owner_user_id": "owner",
        "created_at": STAMP,
        "updated_at": STAMP,
        "logo_path": None,
        "brand_kits": None,
    }
    rows = [
        dict(
            base,
            id=FIRST,
            logo_path="private/logo.png",
            brand_kits={
                "status": "complete",
                "summary": "Outdoor gear",
                "tone": "friendly",
                "audience": "Hikers",
                "colors": ["#123456"],
                "tagline": "Go",
                "avoid_words": "cheap",
                "updated_at": STAMP,
            },
        ),
        dict(base, id=SECOND, name="Atlas Studio"),
        dict(base, id=FOREIGN, owner_user_id="other"),
    ]

    class Brands:
        def select(self, fields):
            self.matches = rows
            return self

        def eq(self, key, value):
            self.matches = [row for row in self.matches if row[key] == value]
            return self

        def execute(self):
            return SimpleNamespace(data=self.matches)

    monkeypatch.setattr(
        supabase,
        "get_service_client",
        lambda: SimpleNamespace(table={"brands": Brands()}.__getitem__),
    )
    return token, rows


def read_tool(reader, name, **arguments):
    response = rpc(reader[0], "tools/call", {"name": name, "arguments": arguments})
    assert "private/logo.png" not in response.text
    assert reader[0] not in response.text
    assert settings.MCP_SIGNING_KEY not in response.text
    assert "owner_user_id" not in response.text
    return response.json()["result"]["structuredContent"]


def test_reader_can_distinguish_similarly_named_owned_brands(reader):
    brands = read_tool(reader, "list_brands")["brands"]
    assert {(b["id"], b["name"], b["summary"], b["has_logo"]) for b in brands} == {
        (FIRST, "Atlas", "Outdoor gear", True),
        (SECOND, "Atlas Studio", None, False),
    }


def test_brand_reflects_web_rename_and_logo_removal(reader):
    before = read_tool(reader, "get_brand", brand_id=FIRST)
    assert before["has_logo"] and before["revision"] == STAMP
    reader[1][0].update(
        name="Atlas Outdoors", logo_path=None, updated_at="2026-02-01T00:00:00+00:00"
    )
    after = read_tool(reader, "get_brand", brand_id=FIRST)
    assert after["id"] == FIRST and after["name"] == "Atlas Outdoors"
    assert not after["has_logo"] and after["revision"] != before["revision"]


def test_brand_kit_reports_saved_guidelines_and_web_revision(reader):
    kit = read_tool(reader, "get_brand_kit", brand_id=FIRST)
    assert kit["revision"] == STAMP and kit["status"] == "complete"
    assert kit["answers"] == {
        "tagline": "Go",
        "tone": "friendly",
        "audience": "Hikers",
        "colors": ["#123456"],
        "avoid_words": "cheap",
    }
    reader[1][0]["brand_kits"].update(
        tone="formal", updated_at="2026-03-01T00:00:00+00:00"
    )
    edited = read_tool(reader, "get_brand_kit", brand_id=FIRST)
    assert edited["answers"]["tone"] == "formal"
    assert edited["revision"] != kit["revision"]


def test_owned_brand_without_kit_is_explicitly_absent(reader):
    assert read_tool(reader, "get_brand_kit", brand_id=SECOND) == {
        "brand_id": SECOND,
        "status": "absent",
        "revision": None,
    }


@pytest.mark.parametrize("name", ["get_brand", "get_brand_kit"])
def test_foreign_brand_is_indistinguishable_from_missing(reader, name):
    missing = read_tool(reader, name, brand_id="10000000-0000-4000-8000-000000000004")
    assert missing == {"error": "BRAND_NOT_FOUND"}
    assert read_tool(reader, name, brand_id=FOREIGN) == missing


@pytest.mark.parametrize("name", ["list_brands", "get_brand", "get_brand_kit"])
def test_generate_without_read_cannot_discover_or_call_brand_reads(bearer, name):
    tools = rpc(bearer, "tools/list").json()["result"]["tools"]
    assert name not in {tool["name"] for tool in tools}
    arguments = {} if name == "list_brands" else {"brand_id": FIRST}
    denied = rpc(bearer, "tools/call", {"name": name, "arguments": arguments})
    assert "permissions" in denied.json()["error"]["message"]


def test_read_grant_discovers_brand_tools(reader):
    tools = rpc(reader[0], "tools/list").json()["result"]["tools"]
    assert {"list_brands", "get_brand", "get_brand_kit"} <= {
        tool["name"] for tool in tools
    }
