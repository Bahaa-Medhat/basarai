from datetime import UTC
from types import SimpleNamespace

import pytest

from app import mcp
from tests.test_mcp import ROOT, rpc

pytest_plugins = ["tests.test_mcp"]

ACCOUNT = "/me/agent-allowance"
BRAND = "00000000-0000-4000-8000-000000000010"


@pytest.fixture
def tables(monkeypatch):
    rows = {"agent_allowances": [{"user_id": "other", "daily_limit": 99}]}

    class Table:
        def __init__(self, name):
            self.rows = rows[name]

        def select(self, fields):
            return self

        def eq(self, key, value):
            self.rows = [row for row in self.rows if row[key] == value]
            return self

        def upsert(self, data):
            for row in self.rows:
                if row["user_id"] == data["user_id"]:
                    row.update(data)
                    break
            else:
                self.rows.append(data)
            self.rows = [row for row in self.rows if row["user_id"] == data["user_id"]]
            return self

        def execute(self):
            return SimpleNamespace(data=self.rows)

    monkeypatch.setattr(
        "app.mcp_options.get_service_client", lambda: SimpleNamespace(table=Table)
    )
    return rows


def test_account_requires_configuration_and_zero_pauses(client, flow, tables):
    initial = client.get(ACCOUNT).json()
    assert initial["daily_limit"] is None and initial["remaining"] == 0
    for limit in (3, 0):
        assert client.put(ACCOUNT, json={"daily_limit": limit}).status_code == 200
        saved = client.get(ACCOUNT).json()
        assert saved["daily_limit"] == saved["remaining"] == limit


def test_limit_edits_preserve_usage_until_utc_midnight(
    client, flow, tables, monkeypatch
):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return instant.astimezone(tz)

    instant = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr("app.mcp_options.datetime", Clock, raising=False)
    tables["agent_allowances"].append(
        {"user_id": "owner", "daily_limit": 4, "usage_date": "2026-12-31", "used": 2}
    )
    saved = client.put(ACCOUNT, json={"daily_limit": 3}).json()
    assert saved["remaining"] == 1
    assert datetime.fromisoformat(saved["reset_at"]) == datetime(
        2027, 1, 1, tzinfo=UTC
    )
    instant = datetime(2027, 1, 1, tzinfo=UTC)
    assert client.get(ACCOUNT).json()["remaining"] == 3


def options(token, brand_id=BRAND):
    return rpc(
        token,
        "tools/call",
        {"name": "get_generation_options", "arguments": {"brand_id": brand_id}},
    ).json()


def test_readers_share_allowance_and_see_only_safe_options(
    client, flow, connections, tables
):
    tables["brands"] = [{"id": BRAND, "owner_user_id": "owner", "logo_path": None}]
    tables["provider_keys"] = [
        {
            "brand_id": BRAND,
            "provider": "gemini",
            "is_active": True,
            "vault_secret_id": "private-ref",
        },
        {"brand_id": BRAND, "provider": "openai", "is_active": False},
    ]
    client.put(ACCOUNT, json={"daily_limit": 2})
    for connection in ("first", "second"):
        claims = {"sub": "owner", "connection_id": connection, "scopes": ["read"]}
        connections[connection] = {
            "id": connection, "user_id": "owner", "scopes": ["read"], "revoked_at": None
        }
        token = mcp.sign(ROOT + "/mcp", claims, 3600)
        result = options(token)["result"]
        assert "private-ref" not in str(result)
        data = result["structuredContent"]
        assert data["allowance"]["remaining"] == 2
        assert data["providers"] == {"gemini": True, "openai": False}
        assert data["keys_url"].endswith(f"/{BRAND}/keys")
        assert data["has_logo"] is False
        assert set(data["available_logo_modes"]) == {"none", "prompt"}
        assert set(data["logo_modes"]) == {"none", "prompt", "watermark", "both"}
        assert set(data["requires_logo"]) == {"watermark", "both"}
        assert data["presets"]["instagram_story"]["height"] == 1920


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Discovery must never dispatch to a provider")

    monkeypatch.setattr("httpx.AsyncClient.send", unexpected)
    monkeypatch.setattr("google.genai.Client", unexpected)


def test_options_require_live_read_and_hide_foreign_brands(flow, connections, tables):
    tables["brands"] = [{"id": BRAND, "owner_user_id": "other", "logo_path": "private"}]
    connections["reader"] = {
        "id": "reader", "user_id": "owner", "scopes": ["read"], "revoked_at": None
    }
    token = mcp.sign(
        ROOT + "/mcp", {"sub": "owner", "connection_id": "reader", "scopes": ["read"]}, 3600
    )
    foreign = options(token)["result"]["structuredContent"]
    assert foreign["error"]["code"] == "BRAND_NOT_FOUND"
    tables["brands"].clear()
    assert options(token)["result"]["structuredContent"] == foreign
    connections["reader"]["scopes"] = ["generate"]
    assert "error" in options(token)
