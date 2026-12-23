from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from app import mcp
from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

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
        "/oauth/register", json=dict(client_name="Example", redirect_uris=[CALLBACK])
    )
    assert reg.status_code == 201
    params = dict(
        client_id=reg.json()["client_id"],
        redirect_uri=CALLBACK,
        response_type="code",
        state="a&b",
        resource=ROOT + "/mcp",
        scope="read modify generate",
        code_challenge_method="S256",
        code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    )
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
    assert info == dict(
        client_name="Example",
        redirect_uri=CALLBACK,
        scopes=["read", "modify", "generate"],
    )
    response = client.post("/oauth/consent", json=dict(ticket=ticket, scopes=[]))
    assert not connections
    assert parse_qs(urlsplit(response.json()["redirect"]).query) == dict(
        error=["access_denied"], state=["a&b"]
    )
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
        def insert(self, row):
            if row["id"] in rows:
                raise APIError(
                    dict(code="23505", message="duplicate", details=None, hint=None)
                )
            rows[row["id"]] = {**row, "revoked_at": None}
            return self

        def select(self, fields):
            return self

        def eq(self, key, value):
            self.row = rows.get(value)
            return self

        def execute(self):
            return SimpleNamespace(
                data=[self.row] if getattr(self, "row", None) else []
            )

    monkeypatch.setattr(
        mcp,
        "get_service_client",
        lambda: SimpleNamespace(table=lambda name: Table()),
        raising=False,
    )
    return rows


def approve(flow):
    params, ticket = flow
    response = client.post(
        "/oauth/consent", json=dict(ticket=ticket, scopes=["generate"])
    )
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
        json=dict(jsonrpc="2.0", id=1, method=method, params=params or {}),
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
    for change in [dict(iss="other"), dict(aud=ROOT), dict(exp=1), dict(sub="other")]:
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
            bearer, "tools/call", dict(name="test_" + scope, arguments=args)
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
        json=dict(
            jsonrpc="2.0", id=1, method="tools/call", params={"name": "test_protocol"}
        ),
    )
    assert response.status_code == 400
    assert not calls
