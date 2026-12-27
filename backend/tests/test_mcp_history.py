import base64
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from PIL import Image

from app.config import settings
from app.routers import generations
from tests import test_mcp
from tests.test_generation_history_contract import _sample_row
from tests.test_mcp import (
    CALLBACK,
    VERIFIER,
    client,
    rpc,
)

oauth_flow = test_mcp.flow
agent_connections = test_mcp.connections

BRAND = str(UUID(int=100))
OTHER = str(UUID(int=101))
FOREIGN = str(UUID(int=102))


class Query:
    """In-memory Supabase boundary for rows sharing a creation timestamp."""

    def __init__(self, rows):
        self.rows = rows
        self.single = False

    def select(self, fields):
        return self

    def eq(self, key, value):
        return self.in_(key, [value])

    def in_(self, key, values):
        self.rows = [row for row in self.rows if row[key] in values]
        return self

    def order(self, key, desc):
        self.rows = sorted(self.rows, key=lambda row: row[key], reverse=desc)
        return self

    def or_(self, condition):
        before = condition.split("id.lt.")[1].rstrip(")")
        self.rows = [row for row in self.rows if row["id"] < before]
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    def maybe_single(self):
        self.single = True
        return self

    def execute(self):
        if self.single:
            return SimpleNamespace(data=next(iter(self.rows), None))
        return SimpleNamespace(data=self.rows)


@pytest.fixture
def history(oauth_flow, agent_connections, monkeypatch):
    params, ticket = oauth_flow
    consent = client.post("/oauth/consent", json={"ticket": ticket, "scopes": ["read"]})
    code = parse_qs(urlsplit(consent.json()["redirect"]).query)["code"][0]
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "resource": params["resource"],
            "client_id": params["client_id"],
            "redirect_uri": CALLBACK,
        },
    ).json()["access_token"]
    tables = {
        "brands": [
            {"id": b, "name": "Cafe", "owner_user_id": "other" if b == FOREIGN else "owner"}
            for b in (BRAND, OTHER, FOREIGN)
        ],
        "generations": [
            _sample_row(
                id=str(UUID(int=i)),
                brand_id=BRAND,
                status=status,
                image_path=None,
                error_message="raw provider secret",
                error_code="secret",
            )
            for i, status in enumerate(
                ["failed"] + ["succeeded"] * 24 + ["pending", "processing"]
            )
        ],
    }
    db = SimpleNamespace(table=lambda name: Query(tables[name]))
    monkeypatch.setattr(generations, "get_service_client", lambda: db)

    def call(name, brand_id=BRAND, **args):
        return rpc(
            token,
            "tools/call",
            {"name": name, "arguments": dict(brand_id=brand_id, **args)},
        ).json()

    return call, db, tables["generations"]


def test_terminal_pages_match_web_history_without_provider_errors(history):
    call, _, _ = history
    first = call("list_generations")["result"]["structuredContent"]
    web = client.get(f"/brands/{BRAND}/generations").json()
    assert [item["id"] for item in first["items"]] == [
        item["id"] for item in web["items"]
    ]
    assert first["next_cursor"] == web["next_cursor"]
    last = call("list_generations", cursor=first["next_cursor"])
    assert "secret" not in str(last)
    page = last["result"]["structuredContent"]
    assert [(row["id"], row["status"]) for row in page["items"]] == [
        (str(UUID(int=0)), "failed")
    ]
    assert page["next_cursor"] is None


def test_failed_generation_omits_raw_errors_and_provider_identifiers(history):
    call, _, rows = history
    response = call("get_generation", generation_id=rows[0]["id"])
    assert "secret" not in str(response) and "req_abc" not in str(response)
    detail = response["result"]["structuredContent"]
    assert detail["status"] == "failed" and detail["error_message"]
    assert detail["image_url"] is None


def test_saved_link_and_mcp_preview_show_the_same_image(history):
    call, db, rows = history
    row = rows[1]
    path = f"brands/{BRAND}/generations/{row['id']}.png"
    row["image_path"] = path
    saved = BytesIO()
    Image.new("RGB", (800, 400), "red").save(saved, "PNG")
    objects = {("brand-assets", path): saved.getvalue()}
    db.storage = SimpleNamespace(
        from_=lambda bucket: SimpleNamespace(download=lambda key: objects[bucket, key])
    )
    result = call("get_generation", generation_id=row["id"])["result"]
    detail = result["structuredContent"]
    assert (
        detail["image_url"]
        == f"{settings.SUPABASE_URL}/storage/v1/object/public/brand-assets/{path}"
    )
    assert detail["id"] == row["id"]
    preview = next(block for block in result["content"] if block["type"] == "image")
    assert preview["mimeType"] == "image/png"
    with Image.open(BytesIO(base64.b64decode(preview["data"]))) as image:
        assert image.width < 800 and image.width == 2 * image.height
        assert image.getpixel((0, 0)) == (255, 0, 0)


def test_unreadable_preview_keeps_saved_link(history):
    call, db, rows = history
    row = rows[1]
    row["image_path"] = f"brands/{BRAND}/generations/{row['id']}.png"
    db.storage = SimpleNamespace(
        from_=lambda bucket: SimpleNamespace(download=lambda key: b"invalid")
    )
    result = call("get_generation", generation_id=row["id"])["result"]
    assert result["structuredContent"]["image_url"].endswith(row["image_path"])
    assert [block["type"] for block in result["content"]] == ["text"]


def test_inaccessible_or_unfinished_generations_look_missing(history):
    call, _, rows = history
    rows[2]["brand_id"] = FOREIGN
    missing = call("get_generation", generation_id=str(UUID(int=999)))
    assert missing["result"]["isError"]
    assert call("get_generation", FOREIGN, generation_id=rows[2]["id"]) == missing
    assert call("get_generation", OTHER, generation_id=rows[1]["id"]) == missing
    assert call("get_generation", generation_id=rows[-1]["id"]) == missing
    assert call("list_generations", FOREIGN) == call(
        "list_generations", str(UUID(int=999))
    )
    assert call("list_generations", FOREIGN)["result"]["isError"]


@pytest.mark.parametrize(
    "tool,args",
    [("list_generations", {}), ("get_generation", {"generation_id": str(UUID(int=1))})],
)
def test_removing_read_immediately_denies_history(
    history, agent_connections, tool, args
):
    call, _, _ = history
    assert "structuredContent" in call(tool, **args)["result"]
    next(iter(agent_connections.values()))["scopes"] = ["generate"]
    assert call(tool, **args)["error"]["code"] == -32602


def test_known_failure_reports_safe_reason_instead_of_stored_message(history):
    call, _, rows = history
    rows[0]["error_code"] = "CONTENT_POLICY"
    response = call("get_generation", generation_id=rows[0]["id"])
    assert "secret" not in str(response)
    detail = response["result"]["structuredContent"]
    assert detail["error_code"] == "CONTENT_POLICY"
    assert "content policy" in detail["error_message"]
