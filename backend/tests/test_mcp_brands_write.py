from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import jwt
import pytest
from postgrest.exceptions import APIError

from app.config import settings
from app.routers import brands, kit
from tests import test_mcp
from tests.test_mcp import CALLBACK, VERIFIER, client, rpc

oauth_flow = test_mcp.flow
agent_connections = test_mcp.connections


class FakeDatabase:
    def __init__(self):
        self.tables = {"brands": [], "brand_kits": []}
        self.clock = datetime(2026, 1, 1, tzinfo=UTC)

    def tick(self):
        self.clock += timedelta(seconds=1)
        return self.clock.isoformat()

    def table(self, name):
        return FakeQuery(self, name)


class FakeQuery:
    def __init__(self, db, name):
        self.db = db
        self.name = name
        self.filters = []
        self.single = False
        self.fields = None
        self.operation = None
        self.payload = None
        self.on_conflict = None
        self.desc = False
        self.order_key = None

    def select(self, fields):
        self.operation = "select"
        self.fields = fields
        return self

    def eq(self, key, value):
        self.filters.append((key, ("eq", value)))
        return self

    def in_(self, key, values):
        self.filters.append((key, ("in", list(values))))
        return self

    def order(self, key, desc=False):
        self.order_key = key
        self.desc = desc
        return self

    def maybe_single(self):
        self.single = True
        return self

    def update(self, changes):
        self.operation = "update"
        self.payload = dict(changes)
        return self

    def insert(self, row):
        self.operation = "insert"
        self.payload = dict(row)
        return self

    def upsert(self, row, on_conflict=None):
        self.operation = "upsert"
        self.payload = dict(row)
        self.on_conflict = on_conflict
        return self

    def _match(self, row):
        for key, (kind, value) in self.filters:
            if kind == "eq" and row.get(key) != value:
                return False
            if kind == "in" and row.get(key) not in value:
                return False
        return True

    def _selected(self, row):
        row = deepcopy(row)
        if self.name == "brands" and self.fields and "brand_kits" in self.fields:
            kit_row = next(
                (
                    item
                    for item in self.db.tables["brand_kits"]
                    if item["brand_id"] == row["id"]
                ),
                None,
            )
            row["brand_kits"] = deepcopy(kit_row) if kit_row else None
        if (
            self.fields
            and "*" not in self.fields
            and not (self.name == "brands" and "brand_kits" in self.fields)
        ):
            fields = [field.strip() for field in self.fields.split(",")]
            row = {key: row.get(key) for key in fields}
        return row

    def execute(self):
        rows = self.db.tables[self.name]
        if self.operation == "select":
            matched = [row for row in rows if self._match(row)]
            if self.order_key:
                matched.sort(key=lambda row: row[self.order_key], reverse=self.desc)
            data = [self._selected(row) for row in matched]
            if self.single:
                return SimpleNamespace(data=data[0] if data else None)
            return SimpleNamespace(data=data)
        if self.operation == "update":
            matched = [row for row in rows if self._match(row)]
            if self.name == "brands" and "name" in self.payload:
                for row in matched:
                    for existing in rows:
                        if (
                            existing is not row
                            and existing["owner_user_id"] == row["owner_user_id"]
                            and existing["name"].lower()
                            == self.payload["name"].lower()
                        ):
                            raise APIError(
                                {
                                    "code": "23505",
                                    "message": (
                                        "duplicate key value violates unique constraint "
                                        '"uq_brands_owner_name_ci"'
                                    ),
                                    "details": None,
                                    "hint": None,
                                }
                            )
            for row in matched:
                row.update(deepcopy(self.payload))
                row["updated_at"] = self.db.tick()
            return SimpleNamespace(data=[deepcopy(row) for row in matched])
        if self.operation == "insert":
            row = deepcopy(self.payload)
            if self.name == "brands":
                for existing in rows:
                    if (
                        existing["owner_user_id"] == row["owner_user_id"]
                        and existing["name"].lower() == row["name"].lower()
                    ):
                        raise APIError(
                            {
                                "code": "23505",
                                "message": (
                                    "duplicate key value violates unique constraint "
                                    '"uq_brands_owner_name_ci"'
                                ),
                                "details": None,
                                "hint": None,
                            }
                        )
                row.setdefault("id", str(uuid4()))
                row.setdefault("logo_path", None)
                now = self.db.tick()
                row.setdefault("created_at", now)
                row.setdefault("updated_at", now)
            if self.name == "brand_kits":
                if any(item["brand_id"] == row["brand_id"] for item in rows):
                    raise APIError(
                        {
                            "code": "23505",
                            "message": (
                                "duplicate key value violates unique constraint "
                                '"brand_kits_pkey"'
                            ),
                            "details": None,
                            "hint": None,
                        }
                    )
                row.setdefault("colors", [])
                now = self.db.tick()
                row.setdefault("created_at", now)
                row.setdefault("updated_at", now)
            rows.append(row)
            return SimpleNamespace(data=[deepcopy(row)])
        if self.operation == "upsert":
            keys = (self.on_conflict or "").split(",")
            existing = next(
                (
                    row
                    for row in rows
                    if keys and all(row.get(key) == self.payload.get(key) for key in keys)
                ),
                None,
            )
            if existing:
                existing.update(deepcopy(self.payload))
                existing["updated_at"] = self.db.tick()
                return SimpleNamespace(data=[deepcopy(existing)])
            row = deepcopy(self.payload)
            now = self.db.tick()
            row.setdefault("created_at", now)
            row.setdefault("updated_at", now)
            rows.append(row)
            return SimpleNamespace(data=[deepcopy(row)])
        raise AssertionError("Unsupported query operation")


@pytest.fixture
def db(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(brands, "get_service_client", lambda: database)
    monkeypatch.setattr(kit, "get_service_client", lambda: database)
    monkeypatch.setattr(
        "app.core.supabase.get_service_client", lambda: database
    )
    return database


def token_for(flow, *scopes):
    params, ticket = flow
    consent = client.post(
        "/oauth/consent", json={"ticket": ticket, "scopes": list(scopes)}
    )
    query = parse_qs(urlsplit(consent.json()["redirect"]).query)
    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "code_verifier": VERIFIER,
            "resource": params["resource"],
            "client_id": params["client_id"],
            "redirect_uri": CALLBACK,
        },
    )
    assert response.status_code == 200
    return response.json()["access_token"]


@pytest.fixture
def modifier(oauth_flow, agent_connections):
    return token_for(oauth_flow, "read", "modify")


def call_tool(token, name, arguments=None):
    response = rpc(token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert token not in response.text
    assert settings.MCP_SIGNING_KEY not in response.text
    return response.json()


def ok(token, tool, **arguments):
    result = call_tool(token, tool, arguments)["result"]
    assert "structuredContent" in result, result
    return result["structuredContent"]


def test_create_brand_persists_owned_brand_and_reads_back_in_web(modifier, db):
    created = ok(modifier, "create_brand", name="  Ramadan Cafe  ")
    assert UUID(created["id"])
    assert created["name"] == "Ramadan Cafe"
    assert created["kit_status"] == "not_started"
    assert created["has_logo"] is False
    assert created["revision"] == db.tables["brands"][0]["updated_at"]
    assert db.tables["brands"][0]["owner_user_id"] == "owner"

    fetched = ok(modifier, "get_brand", brand_id=created["id"])
    assert fetched["id"] == created["id"]
    assert fetched["revision"] == created["revision"]

    web = client.get(f"/brands/{created['id']}")
    assert web.status_code == 200
    assert web.json()["id"] == created["id"]
    assert web.json()["name"] == "Ramadan Cafe"
    assert [item["id"] for item in client.get("/brands").json()] == [created["id"]]


def test_update_brand_preserves_other_fields_and_returns_new_revision(modifier, db):
    created = ok(modifier, "create_brand", name="Ramadan Cafe")
    row = db.tables["brands"][0]
    row["logo_path"] = f"brands/{created['id']}/logo.png"
    created_at = row["created_at"]

    updated = ok(
        modifier,
        "update_brand",
        brand_id=created["id"],
        expected_revision=created["revision"],
        name="  Ramadan Kitchen  ",
    )
    assert updated["id"] == created["id"]
    assert updated["name"] == "Ramadan Kitchen"
    assert updated["has_logo"] is True
    assert updated["revision"] != created["revision"]
    assert row["name"] == "Ramadan Kitchen"
    assert row["logo_path"] == f"brands/{created['id']}/logo.png"
    assert row["created_at"] == created_at

    web = client.get(f"/brands/{created['id']}").json()
    assert web["name"] == "Ramadan Kitchen"
    assert datetime.fromisoformat(web["updated_at"]) == datetime.fromisoformat(
        updated["revision"]
    )
    assert f"/brand-assets/brands/{created['id']}/logo.png" in web["logo_url"]


def test_update_brand_rejects_stale_revision_after_web_edit(modifier, db):
    created = ok(modifier, "create_brand", name="Ramadan Cafe")
    web = client.patch(
        f"/brands/{created['id']}", json={"name": "Web Kitchen"}
    )
    assert web.status_code == 200
    before = deepcopy(db.tables["brands"])

    result = call_tool(
        modifier,
        "update_brand",
        {
            "brand_id": created["id"],
            "expected_revision": created["revision"],
            "name": "Agent Kitchen",
        },
    )["result"]["structuredContent"]
    assert result["error"] == "REVISION_CONFLICT"
    assert db.tables["brands"] == before
    assert ok(modifier, "get_brand", brand_id=created["id"])["name"] == "Web Kitchen"


def test_update_brand_invalid_inputs_leave_data_intact(modifier, db):
    created = ok(modifier, "create_brand", name="Ramadan Cafe")
    before = deepcopy(db.tables)
    attempts = [
        {
            "brand_id": created["id"],
            "expected_revision": created["revision"],
            "name": "x",
        },
        {
            "brand_id": created["id"],
            "expected_revision": created["revision"],
            "name": "x" * 121,
        },
        {
            "brand_id": created["id"],
            "expected_revision": created["revision"],
            "name": "   ",
        },
        {"brand_id": created["id"], "name": "No Revision"},
        {
            "brand_id": "not-a-uuid",
            "expected_revision": created["revision"],
            "name": "Valid Name",
        },
    ]
    for arguments in attempts:
        result = call_tool(
            modifier, "update_brand", arguments
        )["result"]["structuredContent"]
        assert result["error"] == "VALIDATION_ERROR"
    assert db.tables == before


def test_update_brand_rejects_foreign_and_missing_brands(modifier, db):
    own = ok(modifier, "create_brand", name="Ramadan Cafe")
    foreign_id = str(uuid4())
    db.tables["brands"].append(
        {
            "id": foreign_id,
            "owner_user_id": "other",
            "name": "Foreign",
            "logo_path": None,
            "created_at": own["revision"],
            "updated_at": own["revision"],
        }
    )
    before = deepcopy(db.tables)

    for brand_id in (foreign_id, str(uuid4())):
        result = call_tool(
            modifier,
            "update_brand",
            {
                "brand_id": brand_id,
                "expected_revision": own["revision"],
                "name": "Taken Over",
            },
        )["result"]["structuredContent"]
        assert result["error"] == "BRAND_NOT_FOUND"
    assert db.tables == before


COMPLETE_KIT = {
    "tagline": "  Taste Ramadan  ",
    "tone": "friendly",
    "audience": "Families",
    "colors": ["#ff0000"],
    "avoid_words": "cheap",
}


def test_update_brand_kit_creates_first_kit_and_reads_back_in_web(modifier, db):
    brand = ok(modifier, "create_brand", name="Ramadan Cafe")
    assert ok(modifier, "get_brand_kit", brand_id=brand["id"]) == {
        "brand_id": brand["id"],
        "status": "absent",
        "revision": None,
    }

    created = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=None,
        **COMPLETE_KIT,
    )
    assert created["brand_id"] == brand["id"]
    assert created["status"] == "complete"
    assert created["revision"] == db.tables["brand_kits"][0]["updated_at"]
    assert created["answers"] == {
        "tagline": "Taste Ramadan",
        "tone": "friendly",
        "audience": "Families",
        "colors": ["#FF0000"],
        "avoid_words": "cheap",
    }
    assert "Brand: Ramadan Cafe" in created["summary"]

    web = client.get(f"/brands/{brand['id']}/kit").json()
    assert web["answers"] == created["answers"]
    assert web["status"] == "complete"
    assert datetime.fromisoformat(web["updated_at"]) == datetime.fromisoformat(
        created["revision"]
    )
    read_back = ok(modifier, "get_brand_kit", brand_id=brand["id"])
    assert read_back["answers"] == created["answers"]
    assert read_back["revision"] == created["revision"]


def test_update_brand_kit_partial_edit_preserves_omitted_fields(modifier, db):
    brand = ok(modifier, "create_brand", name="Ramadan Cafe")
    created = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=None,
        **COMPLETE_KIT,
    )
    completed_at = db.tables["brand_kits"][0]["completed_at"]

    edited = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=created["revision"],
        tone="formal",
    )
    assert db.tables["brand_kits"][0]["completed_at"] == completed_at
    assert edited["answers"] == {
        "tagline": "Taste Ramadan",
        "tone": "formal",
        "audience": "Families",
        "colors": ["#FF0000"],
        "avoid_words": "cheap",
    }
    assert edited["status"] == "complete"
    assert edited["revision"] != created["revision"]
    assert "Tone: formal" in edited["summary"]
    assert "Tagline: Taste Ramadan" in edited["summary"]
    assert db.tables["brand_kits"][0]["avoid_words"] == "cheap"

    cleared = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=edited["revision"],
        tagline=None,
        colors=["#00ff00"],
    )
    assert cleared["answers"] == {
        "tagline": None,
        "tone": "formal",
        "audience": "Families",
        "colors": ["#00FF00"],
        "avoid_words": "cheap",
    }
    assert cleared["status"] == "complete"
    web = client.get(f"/brands/{brand['id']}/kit").json()
    assert web["answers"] == cleared["answers"]


def test_update_brand_kit_starts_partial_kit_then_rejects_stale_web_edit(
    modifier, db
):
    brand = ok(modifier, "create_brand", name="Ramadan Cafe")
    created = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=None,
        tagline="Taste Ramadan",
    )
    assert created["status"] == "in_progress"
    assert created["answers"] == {
        "tagline": "Taste Ramadan",
        "tone": None,
        "audience": None,
        "colors": [],
        "avoid_words": None,
    }

    web = client.put(
        f"/brands/{brand['id']}/kit",
        json={
            "answers": {
                "tagline": "Web Tagline",
                "tone": "formal",
                "audience": "Web Families",
                "colors": ["#0000FF"],
                "avoid_words": "none",
            }
        },
    )
    assert web.status_code == 200
    before = deepcopy(db.tables["brand_kits"])
    result = call_tool(
        modifier,
        "update_brand_kit",
        {
            "brand_id": brand["id"],
            "expected_revision": created["revision"],
            "tone": "playful",
        },
    )["result"]["structuredContent"]
    assert result["error"] == "REVISION_CONFLICT"
    assert db.tables["brand_kits"] == before
    assert client.get(f"/brands/{brand['id']}/kit").json()["answers"]["tone"] == "formal"


def test_update_brand_kit_rejects_wrong_absence_and_revision_expectations(
    modifier, db
):
    brand = ok(modifier, "create_brand", name="Ramadan Cafe")
    before = deepcopy(db.tables)
    missing = call_tool(
        modifier,
        "update_brand_kit",
        {
            "brand_id": brand["id"],
            "expected_revision": brand["revision"],
            "tagline": "Too Early",
        },
    )["result"]["structuredContent"]
    assert missing["error"] == "REVISION_CONFLICT"
    assert db.tables == before

    created = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=None,
        tagline="Taste Ramadan",
    )
    before = deepcopy(db.tables)
    existing = call_tool(
        modifier,
        "update_brand_kit",
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "tagline": "Duplicate First Kit",
        },
    )["result"]["structuredContent"]
    assert existing["error"] == "REVISION_CONFLICT"
    assert db.tables == before
    assert (
        ok(modifier, "get_brand_kit", brand_id=brand["id"])["revision"]
        == created["revision"]
    )


def test_update_brand_kit_invalid_inputs_leave_data_intact(modifier, db):
    brand = ok(modifier, "create_brand", name="Ramadan Cafe")
    before = deepcopy(db.tables)
    invalid = [
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "tone": "angry",
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "colors": ["red"],
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "colors": ["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"],
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "audience": "x",
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "tagline": "x" * 161,
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "avoid_words": "x" * 501,
        },
        {
            "brand_id": brand["id"],
            "expected_revision": None,
        },
        {"brand_id": brand["id"], "tagline": "No Revision"},
        {
            "brand_id": brand["id"],
            "expected_revision": None,
            "colors": None,
        },
    ]
    for arguments in invalid:
        result = call_tool(
            modifier, "update_brand_kit", arguments
        )["result"]["structuredContent"]
        assert result["error"] == "VALIDATION_ERROR", arguments
    assert db.tables == before

    created = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand["id"],
        expected_revision=None,
        tagline="Taste Ramadan",
    )
    before = deepcopy(db.tables)
    for changes in (
        {"tone": "angry"},
        {"colors": ["not-a-color"]},
        {"audience": "x"},
        {"tagline": "x" * 161},
    ):
        result = call_tool(
            modifier,
            "update_brand_kit",
            dict(
                brand_id=brand["id"],
                expected_revision=created["revision"],
                **changes,
            ),
        )["result"]["structuredContent"]
        assert result["error"] == "VALIDATION_ERROR", changes
    assert db.tables == before


def test_update_brand_kit_rejects_foreign_and_missing_brands(modifier, db):
    own = ok(modifier, "create_brand", name="Ramadan Cafe")
    foreign_id = str(uuid4())
    db.tables["brands"].append(
        {
            "id": foreign_id,
            "owner_user_id": "other",
            "name": "Foreign",
            "logo_path": None,
            "created_at": own["revision"],
            "updated_at": own["revision"],
        }
    )
    db.tables["brand_kits"].append(
        {
            "brand_id": foreign_id,
            "tagline": "Private",
            "tone": "formal",
            "audience": "Private audience",
            "colors": ["#123456"],
            "avoid_words": None,
            "summary": "Private summary",
            "status": "complete",
            "completed_at": own["revision"],
            "created_at": own["revision"],
            "updated_at": own["revision"],
        }
    )
    before = deepcopy(db.tables)

    for brand_id in (foreign_id, str(uuid4())):
        result = call_tool(
            modifier,
            "update_brand_kit",
            {
                "brand_id": brand_id,
                "expected_revision": own["revision"],
                "tagline": "Taken Over",
            },
        )["result"]["structuredContent"]
        assert result["error"] == "BRAND_NOT_FOUND"
        assert "Private" not in str(result)
    assert db.tables == before


def test_mcp_uses_revisions_from_web_created_brand_and_kit(modifier, db):
    web_brand = client.post("/brands", json={"name": "Web Brand"})
    assert web_brand.status_code == 201
    brand_id = web_brand.json()["id"]

    brand = ok(modifier, "get_brand", brand_id=brand_id)
    assert brand["name"] == "Web Brand"
    assert datetime.fromisoformat(brand["revision"]) == datetime.fromisoformat(
        web_brand.json()["updated_at"]
    )
    updated = ok(
        modifier,
        "update_brand",
        brand_id=brand_id,
        expected_revision=brand["revision"],
        name="MCP Brand",
    )
    assert updated["name"] == "MCP Brand"
    assert updated["revision"] != brand["revision"]

    web_kit = client.put(
        f"/brands/{brand_id}/kit",
        json={
            "answers": {
                "tagline": "Web Tagline",
                "tone": "formal",
                "audience": "Web Families",
                "colors": ["#0000FF"],
                "avoid_words": "none",
            }
        },
    )
    assert web_kit.status_code == 200
    kit = ok(modifier, "get_brand_kit", brand_id=brand_id)
    assert datetime.fromisoformat(kit["revision"]) == datetime.fromisoformat(
        web_kit.json()["updated_at"]
    )
    edited = ok(
        modifier,
        "update_brand_kit",
        brand_id=brand_id,
        expected_revision=kit["revision"],
        tone="casual",
    )
    assert edited["answers"]["tone"] == "casual"
    assert edited["answers"]["tagline"] == web_kit.json()["answers"]["tagline"]
    assert edited["revision"] != kit["revision"]


def test_create_and_update_brand_reject_duplicate_names(modifier, db):
    created = ok(modifier, "create_brand", name="Ramadan Cafe")
    before = deepcopy(db.tables)
    duplicate = call_tool(
        modifier, "create_brand", {"name": "  ramadan cafe  "}
    )["result"]["structuredContent"]
    assert duplicate["error"] == "DUPLICATE_BRAND_NAME"
    assert db.tables == before

    other = ok(modifier, "create_brand", name="Other Brand")
    before = deepcopy(db.tables)
    clash = call_tool(
        modifier,
        "update_brand",
        {
            "brand_id": other["id"],
            "expected_revision": other["revision"],
            "name": "RAMADAN CAFE",
        },
    )["result"]["structuredContent"]
    assert clash["error"] == "DUPLICATE_BRAND_NAME"
    assert db.tables == before
    assert db.tables["brands"][0]["id"] == created["id"]


def test_modify_tools_require_live_modify_grant(
    oauth_flow, agent_connections, db
):
    read_token = token_for(oauth_flow, "read")
    modify_names = {"create_brand", "update_brand", "update_brand_kit"}
    listed = {
        tool["name"]
        for tool in rpc(read_token, "tools/list").json()["result"]["tools"]
    }
    assert not (modify_names & listed)

    denied = rpc(
        read_token,
        "tools/call",
        {"name": "create_brand", "arguments": {"name": "Ramadan Cafe"}},
    ).json()
    assert "permissions" in denied["error"]["message"]
    assert db.tables["brands"] == []

    token = token_for(oauth_flow, "read", "modify")
    listed = {
        tool["name"]
        for tool in rpc(token, "tools/list").json()["result"]["tools"]
    }
    assert modify_names <= listed
    created = ok(token, "create_brand", name="Ramadan Cafe")
    claims = jwt.decode(token, options={"verify_signature": False})
    agent_connections[claims["connection_id"]]["scopes"] = ["read"]

    before = deepcopy(db.tables)
    denied = rpc(
        token,
        "tools/call",
        {
            "name": "update_brand",
            "arguments": {
                "brand_id": created["id"],
                "expected_revision": created["revision"],
                "name": "Revoked Edit",
            },
        },
    ).json()
    assert "permissions" in denied["error"]["message"]
    assert db.tables == before
