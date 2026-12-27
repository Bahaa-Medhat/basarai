"""Read-only Brand tools for Agent Connections."""

from uuid import UUID

from app import mcp
from app.core import supabase


GUIDELINES = ("tagline", "tone", "audience", "colors", "avoid_words")


def _brands(user_id):
    return (
        supabase.get_service_client()
        .table("brands")
        .select(
            "id,name,created_at,updated_at,logo_path,brand_kits(status,summary,updated_at,"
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


def _owned_brand(user_id, arguments):
    value = arguments.get("brand_id")
    if set(arguments) != {"brand_id"} or not isinstance(value, str):
        return None
    try:
        brand_id = str(UUID(value))
    except ValueError:
        return None
    rows = _brands(user_id).eq("id", brand_id).execute().data
    return rows[0] if rows else None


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
