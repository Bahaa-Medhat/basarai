from datetime import datetime, time, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from app import mcp
from app.config import settings
from app.core.auth import get_current_user
from app.core.supabase import get_service_client
from app.models.generation import LogoModeEnum, ProviderEnum
from app.services.presets import PLATFORM_PRESETS

router = APIRouter()


class Limit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    daily_limit: int = Field(strict=True, ge=0, le=2147483647)


def allowance(user_id):
    rows = (
        get_service_client()
        .table("agent_allowances")
        .select("daily_limit, usage_date, used")
        .eq("user_id", user_id)
        .execute()
        .data
    )
    limit = rows[0]["daily_limit"] if rows else None
    today = datetime.now(timezone.utc).date()
    used = (
        rows[0]["used"]
        if rows and rows[0].get("usage_date") == today.isoformat()
        else 0
    )
    return dict(
        daily_limit=limit,
        remaining=max(0, (limit or 0) - used),
        reset_at=datetime.combine(today + timedelta(days=1), time.min, timezone.utc),
    )


@router.get("/me/agent-allowance")
def read_allowance(user=Depends(get_current_user)):
    return allowance(user.id)


@router.put("/me/agent-allowance")
def set_allowance(body: Limit, user=Depends(get_current_user)):
    get_service_client().table("agent_allowances").upsert(
        dict(user_id=user.id, daily_limit=body.daily_limit)
    ).execute()
    return allowance(user.id)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_id: UUID


def generation_options(user_id, connection_id, arguments):
    brand_id = str(Options.model_validate(arguments).brand_id)
    client = get_service_client()
    brands = (
        client.table("brands")
        .select("logo_path")
        .eq("id", brand_id)
        .eq("owner_user_id", user_id)
        .execute()
        .data
    )
    if not brands:
        return {"error": {"code": "BRAND_NOT_FOUND", "message": "Brand not found"}}

    keys = (
        client.table("provider_keys")
        .select("provider")
        .eq("brand_id", brand_id)
        .eq("is_active", True)
        .execute()
        .data
    )
    active = {row["provider"] for row in keys}
    has_logo = bool(brands[0]["logo_path"])
    requires_logo = [LogoModeEnum.watermark, LogoModeEnum.both]
    web = settings.MCP_WEB_URL.rstrip("/")
    return {
        "brand_id": brand_id,
        "presets": {
            name: dict(width=w, height=h, label=label)
            for name, (w, h, label) in PLATFORM_PRESETS.items()
        },
        "has_logo": has_logo,
        "logo_modes": list(LogoModeEnum),
        "requires_logo": requires_logo,
        "available_logo_modes": [
            mode for mode in LogoModeEnum if has_logo or mode not in requires_logo
        ],
        "providers": {
            provider.value: provider.value in active for provider in ProviderEnum
        },
        "keys_url": f"{web}/{brand_id}/keys",
        "account_url": f"{web}/account",
        "allowance": allowance(user_id),
        "prerequisites": (
            "Generate permission, remaining agent allowance and an active Provider Key "
            "are required. Add missing keys in Basar at keys_url. Upload a logo before "
            "using watermark or both. A Brand Kit is optional."
        ),
    }


mcp.register_tool(
    "get_generation_options",
    "read",
    "Check Brand presets, logo requirements, active Provider Keys and daily agent allowance.",
    Options.model_json_schema(),
    generation_options,
)
