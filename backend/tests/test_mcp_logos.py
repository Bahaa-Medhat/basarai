import base64
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID

import pytest
from PIL import Image

from app import mcp
from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app
from app.routers import brands as brands_router
from app.services.watermark import apply_watermark
from tests.test_mcp import ROOT, client, rpc

pytest_plugins = ["tests.test_mcp"]

BRAND = str(UUID(int=200))
FOREIGN = str(UUID(int=201))
STAMP = "2026-01-01T00:00:00+00:00"


class FakeBucket:
    def __init__(self, db):
        self.db = db

    def upload(self, path, data, options=None):
        self.db.uploads.append((path, data, options))
        self.db.objects[path] = bytes(data)

    def remove(self, paths):
        self.db.removals.append(list(paths))
        for path in paths:
            self.db.objects.pop(path, None)

    def download(self, path):
        return self.db.objects[path]


class Query:
    def __init__(self, db, rows):
        self.db = db
        self.rows = rows
        self.mode = "select"
        self.changes = None
        self.filters = []
        self.single = False

    def select(self, fields):
        self.mode = "select"
        return self

    def update(self, changes):
        self.mode = "update"
        self.changes = changes
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def maybe_single(self):
        self.single = True
        return self

    def execute(self):
        if self.mode == "update":
            if self.db.before_update:
                hook, self.db.before_update = self.db.before_update, None
                hook()
            matched = [
                row
                for row in self.rows
                if all(row.get(key) == value for key, value in self.filters)
            ]
            for row in matched:
                row.update(self.changes)
            return SimpleNamespace(data=[dict(row) for row in matched])
        matched = [
            dict(row)
            for row in self.rows
            if all(row.get(key) == value for key, value in self.filters)
        ]
        if self.single:
            return SimpleNamespace(data=matched[0] if matched else None)
        return SimpleNamespace(data=matched)


class FakeDB:
    def __init__(self):
        self.tables = {
            "brands": [],
            "brand_kits": [],
            "provider_keys": [],
            "agent_allowances": [],
        }
        self.objects = {}
        self.uploads = []
        self.removals = []
        self.before_update = None
        self.storage = SimpleNamespace(from_=lambda bucket: FakeBucket(self))

    def table(self, name):
        return Query(self, self.tables[name])


def make_image(fmt="PNG", size=(800, 400), color=(0, 255, 0), mode="RGB"):
    out = BytesIO()
    Image.new(mode, size, color).save(out, format=fmt)
    return out.getvalue()


def b64(data):
    return base64.b64encode(data).decode("ascii")


def call(token, name, **arguments):
    return rpc(
        token, "tools/call", {"name": name, "arguments": arguments}
    ).json()["result"]["structuredContent"]


@pytest.fixture
def logos(monkeypatch, connections):
    monkeypatch.setattr(settings, "MCP_ISSUER", ROOT)
    monkeypatch.setattr(settings, "MCP_SIGNING_KEY", "x" * 48, raising=False)
    db = FakeDB()
    db.tables["brands"] = [
        {
            "id": BRAND,
            "name": "Atlas",
            "owner_user_id": "owner",
            "logo_path": f"brands/{BRAND}/logo.jpg",
            "created_at": STAMP,
            "updated_at": STAMP,
            "brand_kits": None,
        },
        {
            "id": FOREIGN,
            "name": "Other",
            "owner_user_id": "other",
            "logo_path": f"brands/{FOREIGN}/logo.png",
            "created_at": STAMP,
            "updated_at": STAMP,
            "brand_kits": None,
        },
    ]
    prior = make_image("JPEG", (200, 200), (0, 0, 255))
    db.objects[f"brands/{BRAND}/logo.jpg"] = prior
    db.objects[f"brands/{FOREIGN}/logo.png"] = prior
    monkeypatch.setattr("app.mcp_logos.get_service_client", lambda: db)
    monkeypatch.setattr("app.mcp_options.get_service_client", lambda: db)
    monkeypatch.setattr(brands_router, "get_service_client", lambda: db)
    from app.core import supabase

    monkeypatch.setattr(supabase, "get_service_client", lambda: db)
    connections["writer"] = {
        "id": "writer",
        "user_id": "owner",
        "scopes": ["read", "modify"],
        "revoked_at": None,
    }
    token = mcp.sign(
        ROOT + "/mcp",
        {"sub": "owner", "connection_id": "writer", "scopes": ["read", "modify"]},
        3600,
    )
    return SimpleNamespace(db=db, token=token, row=db.tables["brands"][0])


def state(logos):
    return (
        logos.row["logo_path"],
        logos.row["updated_at"],
        dict(logos.db.objects),
        len(logos.db.uploads),
        len(logos.db.removals),
    )


@pytest.mark.parametrize(
    "extra,code",
    [
        ({"image_base64": "not base64!"}, "VALIDATION_ERROR"),
        ({"image_base64": b64(b"plain text, not an image")}, "VALIDATION_ERROR"),
        (
            {"image_base64": b64(make_image("GIF", (50, 50), 0, "P"))},
            "INVALID_FILE_TYPE",
        ),
        (
            {"image_base64": b64(b"x" * (5 * 1024 * 1024 + 1))},
            "VALIDATION_ERROR",
        ),
        ({"image_path": "/tmp/logo.png"}, "VALIDATION_ERROR"),
        ({"image_base64": b64(b"/tmp/logo.png")}, "VALIDATION_ERROR"),
    ],
)
def test_invalid_logo_content_leaves_prior_logo_intact(logos, extra, code):
    before = state(logos)
    result = call(
        logos.token,
        "upload_logo",
        brand_id=BRAND,
        expected_revision=STAMP,
        **extra,
    )
    assert result["error"]["code"] == code
    assert state(logos) == before


def test_stale_revision_is_rejected_and_leaves_prior_logo_intact(logos):
    before = state(logos)
    result = call(
        logos.token,
        "upload_logo",
        brand_id=BRAND,
        expected_revision="2025-12-31T00:00:00+00:00",
        image_base64=b64(make_image("PNG")),
    )
    assert result["error"]["code"] == "REVISION_CONFLICT"
    assert state(logos) == before


def test_concurrent_web_edit_cannot_be_overwritten_by_mcp_upload(logos):
    new_stamp = "2026-02-01T00:00:00+00:00"

    def web_edit():
        logos.row["name"] = "Renamed"
        logos.row["updated_at"] = new_stamp

    logos.db.before_update = web_edit
    before_objects = dict(logos.db.objects)
    result = call(
        logos.token,
        "upload_logo",
        brand_id=BRAND,
        expected_revision=STAMP,
        image_base64=b64(make_image("PNG")),
    )
    assert result["error"]["code"] == "REVISION_CONFLICT"
    assert logos.row["logo_path"] == f"brands/{BRAND}/logo.jpg"
    assert logos.row["updated_at"] == new_stamp
    assert logos.db.objects == before_objects
    assert logos.db.uploads == [] and logos.db.removals == []


def test_upload_logo_requires_live_modify_grant(logos, connections):
    before = state(logos)
    modifier_tools = rpc(logos.token, "tools/list").json()["result"]["tools"]
    assert "upload_logo" in {tool["name"] for tool in modifier_tools}
    connections["reader"] = {
        "id": "reader", "user_id": "owner", "scopes": ["read"], "revoked_at": None
    }
    reader = mcp.sign(
        ROOT + "/mcp",
        {"sub": "owner", "connection_id": "reader", "scopes": ["read"]},
        3600,
    )
    tools = rpc(reader, "tools/list").json()["result"]["tools"]
    assert "upload_logo" not in {tool["name"] for tool in tools}
    denied = rpc(
        reader,
        "tools/call",
        {
            "name": "upload_logo",
            "arguments": {
                "brand_id": BRAND,
                "expected_revision": STAMP,
                "image_base64": b64(make_image()),
            },
        },
    )
    assert "permissions" in denied.json()["error"]["message"]
    assert state(logos) == before

    connections["writer"]["scopes"] = ["read"]
    revoked_grant = rpc(
        logos.token,
        "tools/call",
        {
            "name": "upload_logo",
            "arguments": {
                "brand_id": BRAND,
                "expected_revision": STAMP,
                "image_base64": b64(make_image()),
            },
        },
    )
    assert "permissions" in revoked_grant.json()["error"]["message"]
    assert state(logos) == before


def test_foreign_or_missing_brand_is_not_found_and_unchanged(logos):
    before = state(logos)
    foreign_before = dict(logos.db.tables["brands"][1])
    for brand_id in (FOREIGN, str(UUID(int=999))):
        result = call(
            logos.token,
            "upload_logo",
            brand_id=brand_id,
            expected_revision=STAMP,
            image_base64=b64(make_image()),
        )
        assert result["error"]["code"] == "BRAND_NOT_FOUND"
    assert state(logos) == before
    assert logos.db.tables["brands"][1] == foreign_before


def test_upload_makes_watermark_modes_available(logos):
    logos.row["logo_path"] = None
    logos.db.objects.pop(f"brands/{BRAND}/logo.jpg")
    before = call(logos.token, "get_generation_options", brand_id=BRAND)
    assert before["has_logo"] is False
    assert "watermark" not in before["available_logo_modes"]
    outcome = call(
        logos.token,
        "upload_logo",
        brand_id=BRAND,
        expected_revision=STAMP,
        image_base64=b64(make_image("PNG")),
    )
    assert "error" not in outcome
    after = call(logos.token, "get_generation_options", brand_id=BRAND)
    assert after["has_logo"] is True
    assert {"watermark", "both"} <= set(after["available_logo_modes"])


def test_web_logo_upload_shares_validation_and_processing(logos):
    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="a@example.org"
    )
    try:
        uploaded = client.post(
            f"/brands/{BRAND}/logo",
            files={
                "file": (
                    "logo.png",
                    make_image("PNG", (800, 400), (0, 0, 255)),
                    "image/png",
                )
            },
        )
        assert uploaded.status_code == 200
        assert f"brands/{BRAND}/logo.png" in uploaded.json()["logo_url"]
        assert logos.row["logo_path"] == f"brands/{BRAND}/logo.png"
        before = state(logos)
        rejected = client.post(
            f"/brands/{BRAND}/logo",
            files={
                "file": ("logo.gif", make_image("GIF", (10, 10), 0, "P"), "image/gif")
            },
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "INVALID_FILE_TYPE"
        assert state(logos) == before
    finally:
        app.dependency_overrides.pop(get_current_user)


def test_upload_logo_replaces_logo_and_updates_revision(logos):
    before = call(logos.token, "get_brand", brand_id=BRAND)
    assert before["has_logo"] is True and before["revision"] == STAMP
    prior = make_image("PNG", (800, 400), (0, 255, 0))
    outcome = call(
        logos.token,
        "upload_logo",
        brand_id=BRAND,
        expected_revision=STAMP,
        image_base64=b64(prior),
        mime_type="image/png",
    )
    assert "error" not in outcome
    assert outcome["brand_id"] == BRAND
    assert outcome["has_logo"] is True
    assert outcome["revision"] != STAMP
    new_path = f"brands/{BRAND}/logo.png"
    assert outcome["logo_url"].startswith(
        f"{settings.SUPABASE_URL}/storage/v1/object/public/"
        f"{settings.STORAGE_BUCKET}/{new_path}"
    )
    assert logos.row["logo_path"] == new_path
    assert logos.row["updated_at"] == outcome["revision"]
    assert logos.db.uploads[-1][0] == new_path
    assert f"brands/{BRAND}/logo.jpg" not in logos.db.objects
    assert [f"brands/{BRAND}/logo.jpg"] in logos.db.removals
    stored = logos.db.objects[new_path]
    with Image.open(BytesIO(stored)) as image:
        assert image.format == "PNG"
        assert image.size == (512, 256)
        assert image.getpixel((0, 0)) == (0, 255, 0)
    watermarked = Image.open(
        BytesIO(apply_watermark(make_image("PNG", (1080, 1080), (255, 0, 0)), stored))
    ).convert("RGB")
    assert watermarked.getpixel((10, 10)) == (255, 0, 0)
    logo_w = round(1080 * 0.15)
    center = 1080 - 20 - logo_w // 2
    assert watermarked.getpixel((center, center))[1] > watermarked.getpixel(
        (center, center)
    )[0]
    after = call(logos.token, "get_brand", brand_id=BRAND)
    assert after["has_logo"] is True and after["revision"] == outcome["revision"]
    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="a@example.org"
    )
    try:
        web = client.get(f"/brands/{BRAND}").json()
    finally:
        app.dependency_overrides.pop(get_current_user)
    assert new_path in web["logo_url"]
    assert datetime.fromisoformat(web["updated_at"]) == (
        datetime.fromisoformat(outcome["revision"])
    )
    assert f"brands/{BRAND}/logo.jpg" not in str(web)
