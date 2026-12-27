"""Brand and Brand Kit tools for Agent Connections."""

from uuid import UUID

from postgrest.exceptions import APIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import mcp
from app.core import supabase
from app.models.brand import CreateBrandRequest, UpdateBrandRequest
from app.models.kit import KitAnswers, ToneEnum
from app.services.kit_writes import kit_fields


GUIDELINES = ("tagline", "tone", "audience", "colors", "avoid_words")


class CreateBrandArgs(CreateBrandRequest):
    model_config = ConfigDict(extra="forbid")


class UpdateBrandArgs(UpdateBrandRequest):
    model_config = ConfigDict(extra="forbid")

    brand_id: UUID
    expected_revision: str = Field(min_length=1)


class UpdateBrandKitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: UUID
    expected_revision: str | None
    tagline: str | None = None
    tone: ToneEnum | None = None
    audience: str | None = None
    colors: list[str] = Field(default_factory=list)
    avoid_words: str | None = None


def _error(code, message):
    return {"error": code, "message": message}


def _validation_error(exc):
    details = exc.errors()
    message = (
        details[0].get("msg", "Invalid tool arguments")
        if details
        else "Invalid tool arguments"
    )
    if message.startswith("Value error, "):
        message = message.removeprefix("Value error, ")
    return _error("VALIDATION_ERROR", message)


def _revision_conflict(subject):
    return _error(
        "REVISION_CONFLICT",
        f"{subject} changed since the expected revision; reload and retry",
    )


def _duplicate_brand_name(exc):
    return "uq_brands_owner_name_ci" in str(exc) or "duplicate key" in str(exc)


def _brands(user_id):
    return (
        supabase.get_service_client()
        .table("brands")
        .select(
            "id,name,created_at,updated_at,logo_path,"
            "brand_kits(status,summary,updated_at,completed_at,"
            + ",".join(GUIDELINES)
            + ")"
        )
        .eq("owner_user_id", user_id)
    )


def _summary(row):
    kit = row["brand_kits"] or {}
    return {
        "id": row["id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "has_logo": bool(row["logo_path"]),
        "kit_status": kit.get("status", "not_started"),
        "summary": kit.get("summary"),
    }


def list_brands(user_id, connection_id, arguments):
    if arguments:
        return {"error": "list_brands takes no arguments"}
    return {"brands": [_summary(row) for row in _brands(user_id).execute().data]}


def create_brand(user_id, connection_id, arguments):
    try:
        args = CreateBrandArgs.model_validate(arguments)
    except ValidationError as exc:
        return _validation_error(exc)
    try:
        result = (
            supabase.get_service_client()
            .table("brands")
            .insert(
                {
                    "owner_user_id": user_id,
                    "name": args.name,
                    "logo_path": None,
                }
            )
            .execute()
        )
    except APIError as exc:
        if _duplicate_brand_name(exc):
            return _error(
                "DUPLICATE_BRAND_NAME", "A brand with this name already exists"
            )
        raise
    row = {**result.data[0], "brand_kits": None}
    return {**_summary(row), "revision": row["updated_at"]}


def _find_brand(user_id, brand_id):
    rows = _brands(user_id).eq("id", str(brand_id)).execute().data
    return rows[0] if rows else None


def _owned_brand(user_id, arguments):
    value = arguments.get("brand_id")
    if set(arguments) != {"brand_id"} or not isinstance(value, str):
        return None
    try:
        brand_id = str(UUID(value))
    except ValueError:
        return None
    return _find_brand(user_id, brand_id)


def update_brand(user_id, connection_id, arguments):
    try:
        args = UpdateBrandArgs.model_validate(arguments)
    except ValidationError as exc:
        return _validation_error(exc)
    brand = _find_brand(user_id, args.brand_id)
    if not brand:
        return _error("BRAND_NOT_FOUND", "Brand not found")
    if brand["updated_at"] != args.expected_revision:
        return _revision_conflict("Brand")
    if args.name == brand["name"]:
        return {**_summary(brand), "revision": brand["updated_at"]}
    try:
        result = (
            supabase.get_service_client()
            .table("brands")
            .update({"name": args.name})
            .eq("id", str(args.brand_id))
            .eq("owner_user_id", user_id)
            .eq("updated_at", args.expected_revision)
            .execute()
        )
    except APIError as exc:
        if _duplicate_brand_name(exc):
            return _error(
                "DUPLICATE_BRAND_NAME", "A brand with this name already exists"
            )
        raise
    if not result.data:
        return _revision_conflict("Brand")
    row = {**result.data[0], "brand_kits": brand.get("brand_kits")}
    return {**_summary(row), "revision": row["updated_at"]}


def _kit_view(brand_id, row):
    return {
        "brand_id": brand_id,
        "status": row["status"],
        "revision": row["updated_at"],
        "summary": row.get("summary"),
        "answers": {
            key: (row.get("colors") or []) if key == "colors" else row.get(key)
            for key in GUIDELINES
        },
    }


def update_brand_kit(user_id, connection_id, arguments):
    try:
        args = UpdateBrandKitArgs.model_validate(arguments)
    except ValidationError as exc:
        return _validation_error(exc)
    brand = _find_brand(user_id, args.brand_id)
    if not brand:
        return _error("BRAND_NOT_FOUND", "Brand not found")
    existing = brand.get("brand_kits")
    current_revision = existing["updated_at"] if existing else None
    if args.expected_revision != current_revision:
        return _revision_conflict("Brand Kit")
    patch = {
        field: getattr(args, field)
        for field in GUIDELINES
        if field in args.model_fields_set
    }
    if not patch:
        return _error(
            "VALIDATION_ERROR",
            "Provide at least one Brand Kit guideline to update",
        )
    stored = existing or {}
    answers = {
        "tagline": stored.get("tagline"),
        "tone": stored.get("tone"),
        "audience": stored.get("audience"),
        "colors": stored.get("colors") or [],
        "avoid_words": stored.get("avoid_words"),
        **patch,
    }
    try:
        kit = KitAnswers(**answers)
    except ValidationError as exc:
        return _validation_error(exc)
    fields = kit_fields(brand["name"], kit, existing)
    client = supabase.get_service_client()
    brand_id = str(args.brand_id)
    if existing:
        result = (
            client.table("brand_kits")
            .update(fields)
            .eq("brand_id", brand_id)
            .eq("updated_at", args.expected_revision)
            .execute()
        )
        if not result.data:
            return _revision_conflict("Brand Kit")
    else:
        try:
            result = (
                client.table("brand_kits")
                .insert({"brand_id": brand_id, **fields})
                .execute()
            )
        except APIError as exc:
            if getattr(exc, "code", None) == "23505" or "duplicate key" in str(exc):
                return _revision_conflict("Brand Kit")
            raise
        if not result.data:
            return _revision_conflict("Brand Kit")
    return _kit_view(brand_id, result.data[0])


def get_brand(user_id, connection_id, arguments):
    row = _owned_brand(user_id, arguments)
    if not row:
        return {"error": "BRAND_NOT_FOUND"}
    return {**_summary(row), "revision": row["updated_at"]}


def get_brand_kit(user_id, connection_id, arguments):
    row = _owned_brand(user_id, arguments)
    if not row:
        return {"error": "BRAND_NOT_FOUND"}
    kit = row["brand_kits"]
    if kit is None:
        return {"brand_id": row["id"], "status": "absent", "revision": None}
    return {
        "brand_id": row["id"],
        "status": kit["status"],
        "revision": kit["updated_at"],
        "summary": kit["summary"],
        "answers": {key: kit[key] for key in GUIDELINES},
    }


def register_tools():
    by_id = {
        "type": "object",
        "properties": {"brand_id": {"type": "string", "format": "uuid"}},
        "required": ["brand_id"],
        "additionalProperties": False,
    }
    mcp.register_tool(
        "get_brand",
        "read",
        "Read current Brand details and revision.",
        by_id,
        get_brand,
    )
    mcp.register_tool(
        "list_brands",
        "read",
        "List owned Brands. Clarify ambiguous matches by ID.",
        {"type": "object", "additionalProperties": False},
        list_brands,
    )
    mcp.register_tool(
        "get_brand_kit",
        "read",
        "Read saved Brand Kit guidelines and revision.",
        by_id,
        get_brand_kit,
    )
    mcp.register_tool(
        "create_brand",
        "modify",
        "Create an owned Brand and return its ID and revision.",
        CreateBrandArgs.model_json_schema(),
        create_brand,
    )
    mcp.register_tool(
        "update_brand",
        "modify",
        "Rename an owned Brand using its expected revision.",
        UpdateBrandArgs.model_json_schema(),
        update_brand,
    )
    mcp.register_tool(
        "update_brand_kit",
        "modify",
        "Create or partially update a Brand Kit using its expected revision.",
        UpdateBrandKitArgs.model_json_schema(),
        update_brand_kit,
    )
