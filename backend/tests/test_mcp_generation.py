import copy
import hashlib
import json
import threading
import time as time_module
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from PIL import Image
from postgrest.exceptions import APIError

from app import mcp
from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app
from app.services.providers.base import ProviderError, ProviderResult
from tests.test_mcp import ROOT, client, rpc

pytest_plugins = ["tests.test_mcp"]

BRAND = str(UUID(int=100))
FOREIGN_BRAND = str(UUID(int=101))
STAMP = "2026-01-01T00:00:00+00:00"
GENERATE_ARGS = dict(
    brand_id=BRAND,
    provider="openai",
    brief="A warm Ramadan coffee evening",
    platform_preset="instagram_post",
    logo_mode="none",
    request_id="req-1",
)


def utc_now():
    return datetime.now(timezone.utc)


def parse_ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def png_bytes(size=(32, 32), color="white"):
    output = BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


class FakeStorageBucket:
    def __init__(self, db, bucket):
        self.db = db
        self.bucket = bucket

    def upload(self, path, content, options=None):
        with self.db.lock:
            self.db.objects[(self.bucket, path)] = bytes(content)
            return {"path": path}

    def download(self, path):
        with self.db.lock:
            return self.db.objects[(self.bucket, path)]

    def remove(self, paths):
        with self.db.lock:
            for path in paths:
                self.db.objects.pop((self.bucket, path), None)
            return []


class FakeQuery:
    def __init__(self, db, name):
        self.db = db
        self.name = name
        self.op = None
        self.matches = None
        self.fields = None
        self.changes = None
        self.insert_row = None
        self.single = False
        self.orders = []
        self.limit_count = None

    def table(self, name):
        return FakeQuery(self.db, name)

    def select(self, fields):
        self.op = "select"
        self.fields = fields
        return self

    def eq(self, key, value):
        if self.matches is None:
            self.matches = self._rows()
        self.matches = [row for row in self.matches if row.get(key) == value]
        return self

    def in_(self, key, values):
        if self.matches is None:
            self.matches = self._rows()
        self.matches = [row for row in self.matches if row.get(key) in values]
        return self

    def is_(self, key, value):
        return self.eq(key, None if value == "null" else value)

    def order(self, key, desc=False):
        self.orders.append((key, desc))
        return self

    def limit(self, count):
        self.limit_count = count
        return self

    def or_(self, condition):
        return self

    def maybe_single(self):
        self.single = True
        return self

    def insert(self, row):
        self.op = "insert"
        self.insert_row = row
        return self

    def update(self, changes):
        self.op = "update"
        self.changes = changes
        return self

    def upsert(self, data, **kwargs):
        self.op = "upsert"
        self.insert_row = data
        return self

    def delete(self):
        self.op = "delete"
        return self

    def execute(self):
        with self.db.lock:
            if self.op == "insert":
                row = copy.deepcopy(self.insert_row)
                if self.name == "agent_connections":
                    if any(r["id"] == row["id"] for r in self._rows()):
                        raise APIError(
                            dict(code="23505", message="duplicate", details=None, hint=None)
                        )
                    row.setdefault("revoked_at", None)
                    row.setdefault("created_at", STAMP)
                if self.name == "generations":
                    row.setdefault("provider_request_id", None)
                    row.setdefault("image_path", None)
                    row.setdefault("error_code", None)
                    row.setdefault("error_message", None)
                    row.setdefault("created_at", STAMP)
                    row.setdefault("updated_at", STAMP)
                    row.setdefault("completed_at", None)
                self._rows().append(row)
                return SimpleNamespace(data=[copy.deepcopy(row)])
            if self.op == "upsert":
                row = copy.deepcopy(self.insert_row)
                key = "user_id"
                rows = self._rows()
                for existing in rows:
                    if existing.get(key) == row.get(key):
                        existing.update(row)
                        return SimpleNamespace(data=[copy.deepcopy(existing)])
                rows.append(row)
                return SimpleNamespace(data=[copy.deepcopy(row)])
            if self.matches is None:
                self.matches = list(self._rows())
            matches = list(self.matches)
            if self.op == "update":
                for row in matches:
                    row.update(copy.deepcopy(self.changes))
                return SimpleNamespace(data=[copy.deepcopy(row) for row in matches])
            if self.op == "delete":
                self.db.rows[self.name] = [
                    row for row in self._rows() if row not in matches
                ]
                return SimpleNamespace(data=[copy.deepcopy(row) for row in matches])
            for key, desc in reversed(self.orders):
                matches.sort(key=lambda row: str(row.get(key) or ""), reverse=desc)
            if self.limit_count is not None:
                matches = matches[: self.limit_count]
            data = [copy.deepcopy(row) for row in matches]
            if self.single:
                return SimpleNamespace(data=data[0] if data else None)
            return SimpleNamespace(data=data)

    def _rows(self):
        return self.db.rows.setdefault(self.name, [])


class FakeRpc:
    def __init__(self, db, name, params):
        self.db = db
        self.name = name
        self.params = params

    def execute(self):
        return SimpleNamespace(data=self.db.run_rpc(self.name, self.params))


class FakeClient:
    def __init__(self, db):
        self.db = db
        self.storage = SimpleNamespace(
            from_=lambda bucket: FakeStorageBucket(self.db, bucket)
        )

    def table(self, name):
        return FakeQuery(self.db, name)

    def rpc(self, name, params):
        return FakeRpc(self.db, name, params)


class FakeDB:
    def __init__(self):
        self.lock = threading.RLock()
        self.rows = {
            name: []
            for name in (
                "agent_connections",
                "agent_allowances",
                "agent_generation_requests",
                "brand_kits",
                "brands",
                "generations",
                "profiles",
                "provider_keys",
            )
        }
        self.objects = {}
        self.secrets = {}
        self.client = FakeClient(self)
        self.provider_calls = []

    def add_connection(self, connection_id, user_id="owner", scopes=("generate",)):
        with self.lock:
            if not any(r["id"] == connection_id for r in self.rows["agent_connections"]):
                self.rows["agent_connections"].append(
                    dict(
                        id=connection_id,
                        user_id=user_id,
                        scopes=list(scopes),
                        revoked_at=None,
                        created_at=STAMP,
                    )
                )

    def token(self, connection_id="conn-1", scopes=("generate",), user_id="owner"):
        self.add_connection(connection_id, user_id=user_id, scopes=scopes)
        return mcp.sign(
            ROOT + "/mcp",
            dict(sub=user_id, connection_id=connection_id, scopes=list(scopes)),
            3600,
        )

    def seed_brand(
        self,
        brand_id=BRAND,
        user_id="owner",
        logo_path=None,
        kit=None,
        name="Coffee House",
    ):
        brand = dict(
            id=brand_id,
            name=name,
            owner_user_id=user_id,
            logo_path=logo_path,
            created_at=STAMP,
            updated_at=STAMP,
        )
        with self.lock:
            self.rows["brands"].append(brand)
            if kit is not None:
                self.rows["brand_kits"].append(dict(brand_id=brand_id, **kit))
        return brand

    def seed_key(
        self,
        brand_id=BRAND,
        provider="openai",
        active=True,
        secret_id="vault-secret-reference",
        secret="sk-super-secret-provider-key",
    ):
        key = dict(
            id=str(uuid4()),
            brand_id=brand_id,
            provider=provider,
            is_active=active,
            vault_secret_id=secret_id,
            label="Main",
            key_hint="ecret",
            created_at=STAMP,
        )
        with self.lock:
            self.rows["provider_keys"].append(key)
            self.secrets[secret_id] = secret
        return key

    def set_allowance(self, user_id="owner", daily_limit=5, used=0, usage_date=None):
        row = dict(
            user_id=user_id,
            daily_limit=daily_limit,
            usage_date=(usage_date or utc_now().date()).isoformat()
            if not isinstance(usage_date, str)
            else usage_date,
            used=used,
        )
        with self.lock:
            self.rows["agent_allowances"] = [
                r for r in self.rows["agent_allowances"] if r["user_id"] != user_id
            ]
            self.rows["agent_allowances"].append(row)
        return row

    def run_rpc(self, name, params):
        with self.lock:
            if name == "reserve_agent_generation":
                return self._reserve(params)
            if name == "mark_agent_generation_dispatched":
                return self._mark_dispatched(params)
            if name == "release_agent_generation":
                return self._release(params)
        raise NotImplementedError(name)

    def _find(self, table, **criteria):
        return next(
            (
                row
                for row in self.rows[table]
                if all(row.get(k) == v for k, v in criteria.items())
            ),
            None,
        )

    def _reserve(self, p):
        now = parse_ts(p["p_now"])
        existing = self._find(
            "agent_generation_requests",
            user_id=p["p_user_id"],
            connection_id=p["p_connection_id"],
            request_id=p["p_request_id"],
        )
        if existing is not None:
            if existing["fingerprint"] != p["p_fingerprint"]:
                return {"status": "conflict"}
            if existing["state"] != "pending" or (
                now - parse_ts(existing["updated_at"])
            ) <= timedelta(seconds=150):
                generation = self._find(
                    "generations", id=existing["generation_id"]
                )
                return {
                    "status": "replay",
                    "request": copy.deepcopy(existing),
                    "generation": copy.deepcopy(generation),
                }
        allowance = self._find("agent_allowances", user_id=p["p_user_id"])
        today = now.astimezone(timezone.utc).date()
        reset_at = datetime.combine(
            today + timedelta(days=1), time.min, timezone.utc
        ).isoformat()
        if allowance is None:
            return {
                "status": "unconfigured",
                "allowance": {
                    "daily_limit": None,
                    "remaining": 0,
                    "reset_at": reset_at,
                },
            }
        limit = allowance["daily_limit"]
        if limit == 0:
            return {
                "status": "paused",
                "allowance": {
                    "daily_limit": 0,
                    "remaining": 0,
                    "reset_at": reset_at,
                },
            }
        used = allowance["used"] if allowance["usage_date"] == today.isoformat() else 0
        if existing is not None and existing["usage_date"] == today.isoformat():
            used = max(0, used - 1)
        if used >= limit:
            return {
                "status": "exhausted",
                "allowance": {
                    "daily_limit": limit,
                    "remaining": 0,
                    "reset_at": reset_at,
                },
            }
        if existing is not None:
            self._release({**p, "p_reservation_id": existing["id"]})
        used += 1
        allowance["usage_date"] = today.isoformat()
        allowance["used"] = used
        generation = {
            "id": str(uuid4()),
            "brand_id": p["p_brand_id"],
            "prompt": p["p_prompt"],
            "provider": p["p_provider"],
            "model": p["p_model"],
            "platform_preset": p["p_platform_preset"],
            "width": p["p_width"],
            "height": p["p_height"],
            "logo_mode": p["p_logo_mode"],
            "status": "pending",
            "provider_request_id": None,
            "image_path": None,
            "error_code": None,
            "error_message": None,
            "created_at": p["p_now"],
            "updated_at": p["p_now"],
            "completed_at": None,
        }
        request = {
            "id": str(uuid4()),
            "user_id": p["p_user_id"],
            "connection_id": p["p_connection_id"],
            "request_id": p["p_request_id"],
            "fingerprint": p["p_fingerprint"],
            "generation_id": generation["id"],
            "state": "pending",
            "usage_date": today.isoformat(),
            "created_at": p["p_now"],
            "updated_at": p["p_now"],
            "dispatched_at": None,
            "completed_at": None,
        }
        self.rows["generations"].append(generation)
        self.rows["agent_generation_requests"].append(request)
        return {
            "status": "reserved",
            "request": copy.deepcopy(request),
            "generation": copy.deepcopy(generation),
            "allowance": {
                "daily_limit": limit,
                "remaining": max(0, limit - used),
                "reset_at": reset_at,
            },
        }

    def _mark_dispatched(self, p):
        request = self._find(
            "agent_generation_requests",
            user_id=p["p_user_id"],
            connection_id=p["p_connection_id"],
            request_id=p["p_request_id"],
            id=p["p_reservation_id"],
            state="pending",
        )
        if request is None:
            return False
        request["state"] = "dispatched"
        request["dispatched_at"] = p["p_now"]
        request["updated_at"] = p["p_now"]
        generation = self._find("generations", id=request["generation_id"])
        generation["status"] = "processing"
        generation["updated_at"] = p["p_now"]
        return True

    def _release(self, p):
        request = self._find(
            "agent_generation_requests",
            user_id=p["p_user_id"],
            connection_id=p["p_connection_id"],
            request_id=p["p_request_id"],
            id=p["p_reservation_id"],
            state="pending",
        )
        if request is None:
            return False
        self.rows["agent_generation_requests"].remove(request)
        generation = self._find("generations", id=request["generation_id"])
        if generation is not None and generation["status"] == "pending":
            self.rows["generations"].remove(generation)
        allowance = self._find("agent_allowances", user_id=p["p_user_id"])
        if (
            allowance is not None
            and allowance["usage_date"] == request["usage_date"]
            and allowance["used"] > 0
        ):
            allowance["used"] -= 1
        return True


class Providers:
    def __init__(self, db):
        self.db = db
        self.calls = []
        self.delay = 0
        self.fail_with = None
        self.image = png_bytes((64, 64), "white")
        self.request_id = "provider-request-id"

    async def openai(self, **kwargs):
        return self._call("openai", **kwargs)

    def gemini(self, **kwargs):
        return self._call("gemini", **kwargs)

    def _call(self, name, **kwargs):
        self.calls.append(dict(provider=name, **kwargs))
        if self.delay:
            time_module.sleep(self.delay)
        if self.fail_with is not None:
            raise self.fail_with
        return ProviderResult(image_bytes=self.image, request_id=self.request_id)


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    providers = Providers(db)
    monkeypatch.setattr(settings, "MCP_ISSUER", ROOT)
    monkeypatch.setattr(settings, "MCP_SIGNING_KEY", "s" * 48, raising=False)
    monkeypatch.setattr(settings, "MCP_WEB_URL", "https://basar.example")
    monkeypatch.setattr("app.mcp.get_service_client", lambda: db.client)
    monkeypatch.setattr("app.mcp_options.get_service_client", lambda: db.client)
    monkeypatch.setattr("app.mcp_generation.get_service_client", lambda: db.client)
    monkeypatch.setattr("app.routers.generations.get_service_client", lambda: db.client)
    monkeypatch.setattr(
        "app.mcp_generation.read_secret", lambda secret_id: db.secrets.get(str(secret_id))
    )
    monkeypatch.setattr(
        "app.routers.generations.read_secret",
        lambda secret_id: db.secrets.get(str(secret_id)),
    )
    monkeypatch.setattr("app.services.generation_pipeline.openai_generate", providers.openai)
    monkeypatch.setattr("app.services.generation_pipeline.gemini_generate", providers.gemini)
    return SimpleNamespace(db=db, providers=providers)


def call(token, name, **arguments):
    return rpc(token, "tools/call", dict(name=name, arguments=arguments)).json()


def structured(token, name, **arguments):
    response = call(token, name, **arguments)
    assert "result" in response, response
    assert "structuredContent" in response["result"], response
    return response["result"]["structuredContent"]


def seed_ready(db, **kwargs):
    db.seed_brand(
        kit=kwargs.pop(
            "kit",
            dict(
                status="complete",
                summary="Brand: Coffee House\nTagline: Warm evenings\nTone: friendly\nAudience: Neighbours\nColors: #123456\nAvoid: cheap",
                tagline="Warm evenings",
                tone="friendly",
                audience="Neighbours",
                colors=["#123456"],
                avoid_words="cheap",
                updated_at=STAMP,
            ),
        ),
        **kwargs,
    )
    db.seed_key()
    db.set_allowance(daily_limit=5)


def test_generate_tools_require_generate_not_modify(env):
    modify_token = env.db.token("modify-conn", scopes=("modify",))
    listed = rpc(modify_token, "tools/list").json()["result"]["tools"]
    assert {"generate_image", "get_generation_status"} & {
        tool["name"] for tool in listed
    } == set()
    denied = call(modify_token, "generate_image", **GENERATE_ARGS)
    assert "error" in denied
    assert "permissions" in denied["error"]["message"]
    assert not env.providers.calls

    generate_token = env.db.token("generate-conn", scopes=("generate",))
    listed = rpc(generate_token, "tools/list").json()["result"]["tools"]
    assert {"generate_image", "get_generation_status"} <= {
        tool["name"] for tool in listed
    }


def test_invalid_input_and_missing_prerequisites_never_reserve_or_dispatch(env):
    db = env.db
    seed_ready(db)
    token = db.token()

    foreign = structured(token, "generate_image", **{**GENERATE_ARGS, "brand_id": FOREIGN_BRAND})
    missing = structured(
        token,
        "generate_image",
        **{**GENERATE_ARGS, "brand_id": str(UUID(int=999))},
    )
    assert foreign == missing
    assert foreign["error"]["code"] == "BRAND_NOT_FOUND"

    bad = structured(token, "generate_image", **{**GENERATE_ARGS, "platform_preset": "nope"})
    assert bad["error"]["code"] == "VALIDATION_ERROR"
    short = structured(token, "generate_image", **{**GENERATE_ARGS, "brief": " x "})
    assert short["error"]["code"] == "VALIDATION_ERROR"
    no_request_id = structured(
        token, "generate_image", **{k: v for k, v in GENERATE_ARGS.items() if k != "request_id"}
    )
    assert no_request_id["error"]["code"] == "VALIDATION_ERROR"

    no_logo = structured(
        token, "generate_image", **{**GENERATE_ARGS, "logo_mode": "watermark"}
    )
    assert no_logo["error"]["code"] == "LOGO_REQUIRED"
    assert "logo" in no_logo["error"]["message"].lower()

    db.rows["provider_keys"].clear()
    no_key = structured(token, "generate_image", **GENERATE_ARGS)
    assert no_key["error"]["code"] == "NO_ACTIVE_KEY"
    assert "key" in no_key["error"]["message"].lower()
    assert "/keys" in no_key["error"]["message"]

    assert not env.providers.calls
    assert db.rows["generations"] == []
    assert db.rows["agent_generation_requests"] == []
    assert db.rows["agent_allowances"][0]["used"] == 0


def test_generate_uses_current_kit_shared_pipeline_and_web_history(env):
    db = env.db
    seed_ready(db)
    kit_before = copy.deepcopy(db.rows["brand_kits"])
    token = db.token()
    env.providers.image = png_bytes((800, 800), "white")

    result = structured(token, "generate_image", **GENERATE_ARGS)

    assert result["status"] == "succeeded"
    assert result["request_id"] == "req-1"
    assert result["generation_id"]
    assert result["image_url"].endswith(
        f"brands/{BRAND}/generations/{result['generation_id']}.png"
    )
    assert result["download_filename"].endswith(".png")

    assert len(env.providers.calls) == 1
    provider_call = env.providers.calls[0]
    assert provider_call["provider"] == "openai"
    assert provider_call["model"] == "gpt-image-2"
    assert provider_call["api_key"] == "sk-super-secret-provider-key"
    assert GENERATE_ARGS["brief"] in provider_call["prompt"]
    assert "Warm evenings" in provider_call["prompt"]
    assert "Neighbours" in provider_call["prompt"]
    assert "#123456" in provider_call["prompt"]

    generation = db.rows["generations"][0]
    assert generation["prompt"] == GENERATE_ARGS["brief"]
    assert generation["status"] == "succeeded"
    assert generation["provider"] == "openai"
    assert generation["model"] == "gpt-image-2"
    assert generation["width"] == generation["height"] == 1080
    assert generation["image_path"] == f"brands/{BRAND}/generations/{generation['id']}.png"

    request = db.rows["agent_generation_requests"][0]
    assert request["user_id"] == "owner"
    assert request["connection_id"] == "conn-1"
    assert request["request_id"] == "req-1"
    assert request["generation_id"] == generation["id"]
    assert len(request["fingerprint"]) == 64
    assert request["state"] == "succeeded"
    assert db.rows["agent_allowances"][0]["used"] == 1
    assert db.rows["brand_kits"] == kit_before

    for forbidden in (
        "sk-super-secret-provider-key",
        "vault-secret-reference",
        "provider-request-id",
    ):
        assert forbidden not in json.dumps(result)

    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="owner@example.com"
    )
    try:
        history = client.get(f"/brands/{BRAND}/generations")
    finally:
        app.dependency_overrides.pop(get_current_user)
    assert history.status_code == 200
    items = history.json()["items"]
    assert [item["id"] for item in items] == [result["generation_id"]]
    assert items[0]["status"] == "succeeded"
    assert items[0]["image_url"] == result["image_url"]


def test_watermark_mode_uses_same_postprocessing_and_logo_asset(env):
    db = env.db
    logo_path = f"brands/{BRAND}/logo.png"
    seed_ready(db, logo_path=logo_path)
    db.objects[("brand-assets", logo_path)] = png_bytes((20, 20), "blue")
    db.rows["brand_kits"].clear()
    token = db.token("wm-conn")
    env.providers.image = png_bytes((800, 800), "white")

    result = structured(
        token,
        "generate_image",
        **{**GENERATE_ARGS, "logo_mode": "watermark", "request_id": "wm-1"},
    )

    assert result["status"] == "succeeded"
    generation = db.rows["generations"][0]
    stored = db.objects[("brand-assets", generation["image_path"])]
    with Image.open(BytesIO(stored)) as image:
        assert image.size == (1080, 1080)
        # The watermark is composited in the bottom-right corner.
        corner = image.convert("RGB").getpixel((1080 - 20 - 5, 1080 - 20 - 5))
        assert corner != (255, 255, 255)
    provider_call = env.providers.calls[0]
    assert "=== LOGO ===" not in provider_call["prompt"]


def test_provider_failure_is_sanitized_and_still_consumes_the_allowance(env):
    db = env.db
    seed_ready(db)
    token = db.token()
    env.providers.fail_with = ProviderError(
        "INVALID_KEY", "Your provider key was rejected. Please check your keys."
    )

    result = structured(token, "generate_image", **GENERATE_ARGS)

    assert result["status"] == "failed"
    assert result["error_code"] == "INVALID_KEY"
    assert "key was rejected" in result["error_message"]
    assert "sk-super-secret" not in json.dumps(result)
    assert db.rows["agent_allowances"][0]["used"] == 1
    generation = db.rows["generations"][0]
    assert generation["status"] == "failed"
    assert generation["image_path"] is None
    assert db.objects == {}

    replay = structured(token, "generate_image", **GENERATE_ARGS)
    assert replay["status"] == "failed"
    assert replay["generation_id"] == result["generation_id"]
    assert len(env.providers.calls) == 1


def get_web_history():
    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="owner@example.com"
    )
    try:
        return client.get(f"/brands/{BRAND}/generations")
    finally:
        app.dependency_overrides.pop(get_current_user)


def expected_fingerprint(arguments):
    payload = {
        "brand_id": str(arguments["brand_id"]),
        "provider": arguments["provider"],
        "brief": arguments["brief"].strip(),
        "platform_preset": arguments["platform_preset"],
        "logo_mode": arguments.get("logo_mode", "none"),
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def seed_in_flight_request(
    db,
    *,
    request_id,
    state,
    dispatched_at=None,
    generation_status="processing",
    request_id_value="req-inflight",
    arguments=None,
):
    arguments = arguments or {**GENERATE_ARGS, "request_id": request_id_value}
    generation_id = str(uuid4())
    generation = {
        "id": generation_id,
        "brand_id": BRAND,
        "prompt": arguments["brief"],
        "provider": arguments["provider"],
        "model": "gpt-image-2",
        "platform_preset": arguments["platform_preset"],
        "width": 1080,
        "height": 1080,
        "logo_mode": arguments.get("logo_mode", "none"),
        "status": generation_status,
        "provider_request_id": None,
        "image_path": None,
        "error_code": None,
        "error_message": None,
        "created_at": STAMP,
        "updated_at": STAMP,
        "completed_at": None,
    }
    request = {
        "id": str(uuid4()),
        "user_id": "owner",
        "connection_id": "conn-1",
        "request_id": request_id,
        "fingerprint": expected_fingerprint(arguments),
        "generation_id": generation_id,
        "state": state,
        "usage_date": utc_now().date().isoformat(),
        "created_at": STAMP,
        "updated_at": STAMP,
        "dispatched_at": dispatched_at,
        "completed_at": None,
    }
    with db.lock:
        db.rows["generations"].append(generation)
        db.rows["agent_generation_requests"].append(request)
    return generation, request


def test_unconfigured_and_zero_allowance_skip_without_reservation(env):
    db = env.db
    seed_ready(db)
    token = db.token()
    db.rows["agent_allowances"].clear()

    unconfigured = structured(token, "generate_image", **GENERATE_ARGS)
    assert unconfigured["error"]["code"] == "ALLOWANCE_NOT_CONFIGURED"
    assert "allowed" in unconfigured["error"]["message"].lower() or "allowance" in unconfigured["error"]["message"].lower()
    assert "/account" in unconfigured["error"]["message"]
    assert db.rows["generations"] == []
    assert db.rows["agent_generation_requests"] == []
    assert not env.providers.calls

    db.set_allowance(daily_limit=0, used=0)
    paused = structured(token, "generate_image", **{**GENERATE_ARGS, "request_id": "req-paused"})
    assert paused["error"]["code"] == "ALLOWANCE_PAUSED"
    assert "paused" in paused["error"]["message"].lower()
    assert db.rows["generations"] == []
    assert db.rows["agent_generation_requests"] == []
    assert db.rows["agent_allowances"][0]["used"] == 0
    assert not env.providers.calls


def test_allowance_is_shared_between_connections_and_resets_at_utc_midnight(env, monkeypatch):
    db = env.db

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    instant = datetime(2026, 12, 31, 23, 59, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.mcp_generation.datetime", Clock, raising=False)
    seed_ready(db)
    db.set_allowance(daily_limit=1, used=0, usage_date="2026-12-31")
    token_a = db.token("conn-a")
    token_b = db.token("conn-b")

    first = structured(token_a, "generate_image", **GENERATE_ARGS)
    assert first["status"] == "succeeded"
    exhausted = structured(
        token_b, "generate_image", **{**GENERATE_ARGS, "request_id": "req-b"}
    )
    assert exhausted["error"]["code"] == "ALLOWANCE_EXHAUSTED"
    assert "2027-01-01" in exhausted["error"]["message"]
    assert len(env.providers.calls) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1

    instant = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    after_midnight = structured(
        token_b, "generate_image", **{**GENERATE_ARGS, "request_id": "req-c"}
    )
    assert after_midnight["status"] == "succeeded"
    assert len(env.providers.calls) == 2
    assert db.rows["agent_allowances"][0]["usage_date"] == "2027-01-01"
    assert db.rows["agent_allowances"][0]["used"] == 1


def test_replay_survives_exhaustion_and_prerequisite_changes_and_conflicts(env):
    db = env.db
    seed_ready(db)
    db.set_allowance(daily_limit=1, used=0)
    token = db.token()

    original = structured(token, "generate_image", **GENERATE_ARGS)
    assert original["status"] == "succeeded"

    # Prerequisites may disappear after the original attempt; replay still works.
    db.rows["provider_keys"].clear()
    db.rows["brand_kits"].clear()
    replay = structured(token, "generate_image", **GENERATE_ARGS)
    assert replay["status"] == "succeeded"
    assert replay["generation_id"] == original["generation_id"]
    assert replay["image_url"] == original["image_url"]

    # Aliases normalize to the same input fingerprint.
    alias_replay = structured(
        token,
        "generate_image",
        brand_id=BRAND,
        provider="openai",
        prompt=GENERATE_ARGS["brief"],
        preset=GENERATE_ARGS["platform_preset"],
        client_request_id=GENERATE_ARGS["request_id"],
    )
    assert alias_replay["generation_id"] == original["generation_id"]

    conflict = structured(
        token,
        "generate_image",
        **{**GENERATE_ARGS, "brief": "A completely different brief"},
    )
    assert conflict["error"]["code"] == "REQUEST_ID_CONFLICT"
    assert "request_id" in conflict["error"]["message"]

    db.seed_key()
    exhausted = structured(
        token, "generate_image", **{**GENERATE_ARGS, "request_id": "req-new"}
    )
    assert exhausted["error"]["code"] == "ALLOWANCE_EXHAUSTED"
    assert len(env.providers.calls) == 1
    assert len(db.rows["generations"]) == 1
    assert len(db.rows["agent_generation_requests"]) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1


def test_new_request_id_is_a_new_attempt(env):
    db = env.db
    seed_ready(db)
    token = db.token()

    first = structured(token, "generate_image", **GENERATE_ARGS)
    second = structured(
        token, "generate_image", **{**GENERATE_ARGS, "request_id": "req-2"}
    )

    assert first["status"] == second["status"] == "succeeded"
    assert first["generation_id"] != second["generation_id"]
    assert len(env.providers.calls) == 2
    assert len(db.rows["generations"]) == 2
    assert len(db.rows["agent_generation_requests"]) == 2
    assert db.rows["agent_allowances"][0]["used"] == 2


def test_status_uses_generate_scope_and_originating_connection_only(env):
    db = env.db
    seed_ready(db)
    token_a = db.token("conn-a")
    original = structured(token_a, "generate_image", **GENERATE_ARGS)
    assert len(env.providers.calls) == 1

    status = structured(
        token_a, "get_generation_status", request_id=GENERATE_ARGS["request_id"]
    )
    assert status["status"] == "succeeded"
    assert status["generation_id"] == original["generation_id"]
    assert status["image_url"] == original["image_url"]
    assert status["download_filename"] == original["download_filename"]
    assert len(env.providers.calls) == 1
    serialized = json.dumps(status)
    for forbidden in ("user_id", "connection_id", "fingerprint", "vault", "sk-super"):
        assert forbidden not in serialized

    same_user_other_connection = structured(
        db.token("conn-b"),
        "get_generation_status",
        request_id=GENERATE_ARGS["request_id"],
    )
    other_user = structured(
        db.token("conn-c", user_id="someone-else"),
        "get_generation_status",
        request_id=GENERATE_ARGS["request_id"],
    )
    missing = structured(
        token_a, "get_generation_status", request_id="does-not-exist"
    )
    wrong_brand = structured(
        token_a,
        "get_generation_status",
        request_id=GENERATE_ARGS["request_id"],
        brand_id=FOREIGN_BRAND,
    )
    matching_brand = structured(
        token_a,
        "get_generation_status",
        request_id=GENERATE_ARGS["request_id"],
        brand_id=BRAND,
    )
    assert same_user_other_connection == other_user == missing == wrong_brand == {
        "error": {"code": "GENERATION_NOT_FOUND", "message": "Generation not found"}
    }
    assert matching_brand["status"] == "succeeded"
    assert len(env.providers.calls) == 1

    no_request_id = structured(token_a, "get_generation_status")
    assert no_request_id["error"]["code"] == "VALIDATION_ERROR"
    for scopes in (("read",), ("modify",)):
        token = db.token(f"conn-{scopes[0]}", scopes=scopes)
        listed = rpc(token, "tools/list").json()["result"]["tools"]
        assert "get_generation_status" not in {t["name"] for t in listed}
        denied = call(token, "get_generation_status", request_id="req-1")
        assert "error" in denied
        assert "permissions" in denied["error"]["message"]
    assert len(env.providers.calls) == 1


def test_lost_response_recovers_success_without_second_provider_call(env):
    db = env.db
    seed_ready(db)
    token = db.token()
    original = structured(token, "generate_image", **GENERATE_ARGS)

    # Simulate the process stopping after the Generation committed but before
    # the request row was finalized.
    db.rows["agent_generation_requests"][0]["state"] = "dispatched"
    db.rows["agent_generation_requests"][0]["completed_at"] = None
    db.rows["agent_generation_requests"][0]["dispatched_at"] = utc_now().isoformat()

    status = structured(
        token, "get_generation_status", request_id=GENERATE_ARGS["request_id"]
    )
    assert status["status"] == "succeeded"
    assert status["generation_id"] == original["generation_id"]
    assert status["image_url"] == original["image_url"]
    assert db.rows["agent_generation_requests"][0]["state"] == "succeeded"

    replay = structured(token, "generate_image", **GENERATE_ARGS)
    assert replay["status"] == "succeeded"
    assert replay["generation_id"] == original["generation_id"]
    assert len(env.providers.calls) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1


def test_fresh_dispatched_and_pending_reservations_report_pending(env, monkeypatch):
    db = env.db
    seed_ready(db)
    db.set_allowance(daily_limit=5, used=2)
    token = db.token()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    instant = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.mcp_generation.datetime", Clock, raising=False)
    seed_in_flight_request(
        db,
        request_id="pending-reservation",
        state="pending",
        generation_status="pending",
        dispatched_at=None,
    )
    seed_in_flight_request(
        db,
        request_id="fresh-dispatch",
        state="dispatched",
        dispatched_at=(instant - timedelta(seconds=30)).isoformat(),
        generation_status="processing",
    )

    for request_id in ("pending-reservation", "fresh-dispatch"):
        status = structured(
            token, "get_generation_status", request_id=request_id
        )
        assert status["status"] == "pending"
        assert status["image_url"] is None
        assert status["download_filename"] is None
        assert status["error_code"] is None
        assert status["error_message"] is None
    assert env.providers.calls == []
    history = get_web_history()
    assert history.status_code == 200
    assert history.json()["items"] == []


def test_stale_pending_request_can_retry_at_its_allowance_limit(env, monkeypatch):
    db = env.db
    seed_ready(db)
    db.set_allowance(daily_limit=1, used=1)
    token = db.token()
    _, abandoned = seed_in_flight_request(
        db,
        request_id=GENERATE_ARGS["request_id"],
        arguments=GENERATE_ARGS,
        state="pending",
        generation_status="pending",
    )
    abandoned["updated_at"] = (utc_now() - timedelta(minutes=10)).isoformat()

    def read_secret_after_old_worker_resumes(secret_id):
        old_attempt = {
            "p_user_id": abandoned["user_id"],
            "p_connection_id": abandoned["connection_id"],
            "p_request_id": abandoned["request_id"],
            "p_reservation_id": abandoned["id"],
        }
        assert db.client.rpc(
            "mark_agent_generation_dispatched",
            {**old_attempt, "p_now": utc_now().isoformat()},
        ).execute().data is False
        assert db.client.rpc(
            "release_agent_generation", old_attempt
        ).execute().data is False
        return db.secrets.get(str(secret_id))

    monkeypatch.setattr(
        "app.mcp_generation.read_secret", read_secret_after_old_worker_resumes
    )
    result = structured(token, "generate_image", **GENERATE_ARGS)
    replay = structured(token, "generate_image", **GENERATE_ARGS)

    assert result["status"] == replay["status"] == "succeeded"
    assert len(env.providers.calls) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1
    assert len(db.rows["generations"]) == 1


def test_stale_interruption_becomes_uncertain_and_is_not_resubmitted(
    env, monkeypatch
):
    db = env.db

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    instant = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.mcp_generation.datetime", Clock, raising=False)
    seed_ready(db)
    db.set_allowance(daily_limit=5, used=1, usage_date="2026-12-27")
    token = db.token()
    generation, request = seed_in_flight_request(
        db,
        request_id="req-interrupted",
        state="dispatched",
        dispatched_at=(instant - timedelta(minutes=10)).isoformat(),
        request_id_value="req-interrupted",
    )

    status = structured(
        token, "get_generation_status", request_id="req-interrupted"
    )
    assert status["status"] == "uncertain"
    assert status["generation_id"] == generation["id"]
    assert status["error_code"] == "UNCERTAIN"
    assert "not be retried" in status["error_message"].lower()
    assert request["state"] == "uncertain"
    assert db.rows["generations"][0]["status"] == "processing"
    assert env.providers.calls == []
    assert db.rows["agent_allowances"][0]["used"] == 1
    history = get_web_history()
    assert history.status_code == 200
    assert history.json()["items"] == []

    replay = structured(
        token,
        "generate_image",
        **{**GENERATE_ARGS, "request_id": "req-interrupted"},
    )
    assert replay["status"] == "uncertain"
    assert replay["generation_id"] == generation["id"]
    assert env.providers.calls == []
    assert db.rows["agent_allowances"][0]["used"] == 1

    fresh = structured(
        token,
        "generate_image",
        **{**GENERATE_ARGS, "request_id": "req-fresh-after-interruption"},
    )
    assert fresh["status"] == "succeeded"
    assert fresh["generation_id"] != generation["id"]
    assert len(env.providers.calls) == 1
    assert db.rows["agent_allowances"][0]["used"] == 2


def test_provider_exception_text_is_never_exposed(env):
    db = env.db
    seed_ready(db)
    token = db.token()
    env.providers.fail_with = RuntimeError(
        "raw upstream body including sk-super-secret-provider-key"
    )

    result = structured(token, "generate_image", **GENERATE_ARGS)

    assert result["status"] == "failed"
    assert result["error_code"] == "PROVIDER_SERVER_ERROR"
    assert "sk-super" not in json.dumps(result)
    assert "raw upstream" not in json.dumps(result)
    assert db.rows["agent_allowances"][0]["used"] == 1


def test_missing_vault_secret_releases_reservation_before_dispatch(env, monkeypatch):
    db = env.db
    seed_ready(db)
    token = db.token()
    monkeypatch.setattr("app.mcp_generation.read_secret", lambda secret_id: None)

    result = structured(token, "generate_image", **GENERATE_ARGS)

    assert result["error"]["code"] == "INVALID_KEY"
    assert not env.providers.calls
    assert db.rows["generations"] == []
    assert db.rows["agent_generation_requests"] == []
    assert db.rows["agent_allowances"][0]["used"] == 0


def test_gemini_generation_uses_shared_postprocessing_and_preset_dimensions(env):
    db = env.db
    seed_ready(db)
    db.seed_key(provider="gemini", secret_id="gemini-ref", secret="gemini-secret")
    token = db.token()
    env.providers.image = png_bytes((900, 900), "white")

    result = structured(
        token,
        "generate_image",
        **{
            **GENERATE_ARGS,
            "provider": "gemini",
            "platform_preset": "facebook_cover",
            "request_id": "req-gemini",
        },
    )

    assert result["status"] == "succeeded"
    assert result["width"] == 820 and result["height"] == 312
    call = env.providers.calls[0]
    assert call["provider"] == "gemini"
    assert call["model"] == "gemini-3-pro-image-preview"
    assert call["aspect_ratio"] == "16:9"
    assert call["api_key"] == "gemini-secret"
    generation = db.rows["generations"][0]
    assert generation["model"] == "gemini-3-pro-image-preview"
    assert generation["width"] == 820 and generation["height"] == 312


def test_generate_tool_schema_exposes_canonical_arguments(env):
    db = env.db
    token = db.token()  # noqa: F841
    listed = rpc(token, "tools/list").json()["result"]["tools"]
    tool = next(t for t in listed if t["name"] == "generate_image")
    schema = tool["inputSchema"]
    assert {"brand_id", "provider", "brief", "platform_preset", "request_id"} <= set(
        schema["properties"]
    )
    assert {"brand_id", "provider", "brief", "platform_preset", "request_id"} <= set(
        schema["required"]
    )


def _post_tool(token, name, arguments):
    from fastapi.testclient import TestClient

    with TestClient(app) as local_client:
        response = local_client.post(
            "/mcp",
            headers={"Authorization": "Bearer " + token},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        return response.json()["result"]["structuredContent"]


def test_identical_concurrent_submissions_dispatch_once(env):
    db = env.db
    seed_ready(db)
    db.set_allowance(daily_limit=5, used=0)
    token = db.token()
    env.providers.delay = 0.25
    barrier = threading.Barrier(2)

    def submit(_):
        barrier.wait()
        return _post_tool(token, "generate_image", dict(GENERATE_ARGS))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))

    assert len(env.providers.calls) == 1
    assert len(db.rows["generations"]) == 1
    assert len(db.rows["agent_generation_requests"]) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1
    assert {result["generation_id"] for result in results} == {
        db.rows["generations"][0]["id"]
    }
    assert all("error" not in result for result in results)
    status = structured(
        token, "get_generation_status", request_id=GENERATE_ARGS["request_id"]
    )
    assert status["status"] == "succeeded"
    assert len(env.providers.calls) == 1


def test_two_connections_racing_for_last_slot_dispatch_once(env):
    db = env.db
    seed_ready(db)
    db.set_allowance(daily_limit=1, used=0)
    token_a = db.token("conn-a")
    token_b = db.token("conn-b")
    env.providers.delay = 0.25
    barrier = threading.Barrier(2)

    def submit(pair):
        token, request_id = pair
        barrier.wait()
        return _post_tool(
            token,
            "generate_image",
            {**GENERATE_ARGS, "request_id": request_id},
        )

    pairs = [(token_a, "req-a"), (token_b, "req-b")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, pairs))

    errors = [r for r in results if "error" in r]
    winners = [r for r in results if "error" not in r]
    assert len(errors) == 1
    assert errors[0]["error"]["code"] == "ALLOWANCE_EXHAUSTED"
    assert len(winners) == 1
    assert winners[0]["status"] in ("pending", "succeeded")
    assert len(env.providers.calls) == 1
    assert len(db.rows["generations"]) == 1
    assert len(db.rows["agent_generation_requests"]) == 1
    assert db.rows["agent_allowances"][0]["used"] == 1


def test_web_generation_uses_shared_pipeline_without_touching_agent_allowance(env):
    db = env.db
    seed_ready(db)
    env.providers.image = png_bytes((800, 800), "white")
    app.dependency_overrides[get_current_user] = lambda: User(
        id="owner", email="owner@example.com"
    )
    try:
        response = client.post(
            f"/brands/{BRAND}/generate",
            json={
                "prompt": GENERATE_ARGS["brief"],
                "provider": "openai",
                "platform_preset": "instagram_post",
                "logo_mode": "none",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "succeeded"
        assert data["image_url"].endswith(
            f"brands/{BRAND}/generations/{data['id']}.png"
        )
        history = client.get(f"/brands/{BRAND}/generations")
    finally:
        app.dependency_overrides.pop(get_current_user)

    call_args = env.providers.calls[0]
    assert "Warm evenings" in call_args["prompt"]
    assert len(db.rows["generations"]) == 1
    assert db.rows["agent_generation_requests"] == []
    assert db.rows["agent_allowances"][0]["used"] == 0
    assert [item["id"] for item in history.json()["items"]] == [data["id"]]

@pytest.mark.parametrize("provider_fails", [False, True], ids=["ramadan", "mixed-outcomes"])
def test_ramadan_campaign_respects_two_slots_and_replays_saved_work(env, provider_fails):
    seed_ready(env.db)
    env.db.set_allowance(daily_limit=2)
    token = env.db.token(scopes=("read", "generate"))
    kit_before = copy.deepcopy(env.db.rows["brand_kits"])
    briefs = [
        ("ramadan-iftar", "Invite neighbours to an iftar coffee gathering"),
        ("ramadan-lanterns", "Present a lantern-lit Ramadan coffee table"),
        ("ramadan-greetings", "Share a warm Ramadan greeting from the coffee house"),
    ]
    submissions = [
        {**GENERATE_ARGS, "request_id": request_id, "brief": brief}
        for request_id, brief in briefs
    ]
    first = structured(token, "generate_image", **submissions[0])
    if provider_fails:
        env.providers.fail_with = RuntimeError("Simulated provider outage")
    second = structured(token, "generate_image", **submissions[1])
    env.providers.fail_with = None
    third = structured(token, "generate_image", **submissions[2])

    assert first["status"] == "succeeded"
    if provider_fails:
        assert second["status"] == "failed"
        assert second["error_code"] == "PROVIDER_SERVER_ERROR"
        assert second["image_url"] is None
    else:
        assert second["status"] == "succeeded"
    assert third["error"]["code"] == "ALLOWANCE_EXHAUSTED"
    assert "daily agent generation allowance is exhausted" in third["error"]["message"]

    assert first["generation_id"] != second["generation_id"]
    history = get_web_history()
    assert history.status_code == 200
    items = history.json()["items"]
    assert {item["id"]: item["status"] for item in items} == {
        first["generation_id"]: "succeeded",
        second["generation_id"]: "failed" if provider_fails else "succeeded",
    }
    saved_images = {
        item["id"]: item["image_url"]
        for item in items
        if item["status"] == "succeeded"
    }
    assert saved_images == {
        result["generation_id"]: result["image_url"]
        for result in (first, second)
        if result["status"] == "succeeded"
    }
    assert all(saved_images.values())
    assert len(env.providers.calls) == 2

    for submission, original in zip(submissions[:2], (first, second), strict=True):
        replay = structured(token, "generate_image", **submission)
        assert replay["generation_id"] == original["generation_id"]
        assert replay["status"] == original["status"]
        assert replay["image_url"] == original["image_url"]
    assert len(env.providers.calls) == 2
    assert env.db.rows["brand_kits"] == kit_before
