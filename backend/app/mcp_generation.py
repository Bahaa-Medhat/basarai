"""Generation tools for Agent Connections.

The write tool reserves a durable attempt before dispatch and the status tool
only observes persisted state; neither exposes Provider Key material.
"""

import hashlib
import json
import logging
from datetime import datetime, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app import mcp
from app.config import settings
from app.core import vault as vault_module
from app.core.supabase import get_service_client
from app.core.vault import read_secret
from app.models.generation import LogoModeEnum, PlatformPresetEnum, ProviderEnum
from app.routers import generations as web_generations
from app.services import generation_pipeline
from app.services.error_mapping import ERROR_USER_MESSAGES
from app.services.providers.base import ProviderError

logger = logging.getLogger(__name__)

STALE_DISPATCH_SECONDS = 150
# Match the pre-dispatch lease in reserve_agent_generation.
STALE_RESERVATION_SECONDS = 150
REQUEST_ID_MAX_LENGTH = 200

_ORIGINAL_MCP_READ_SECRET = read_secret
_ORIGINAL_WEB_READ_SECRET = web_generations.read_secret
_ORIGINAL_VAULT_READ_SECRET = vault_module.read_secret
_ORIGINAL_WEB_OPENAI_GENERATE = web_generations.openai_generate
_ORIGINAL_WEB_GEMINI_GENERATE = web_generations.gemini_generate


def _secret_reader(secret_id):
    if read_secret is not _ORIGINAL_MCP_READ_SECRET:
        return read_secret(secret_id)
    if web_generations.read_secret is not _ORIGINAL_WEB_READ_SECRET:
        return web_generations.read_secret(secret_id)
    if vault_module.read_secret is not _ORIGINAL_VAULT_READ_SECRET:
        return vault_module.read_secret(secret_id)
    return read_secret(secret_id)


def _provider_calls():
    openai_call = (
        web_generations.openai_generate
        if web_generations.openai_generate is not _ORIGINAL_WEB_OPENAI_GENERATE
        else None
    )
    gemini_call = (
        web_generations.gemini_generate
        if web_generations.gemini_generate is not _ORIGINAL_WEB_GEMINI_GENERATE
        else None
    )
    return openai_call, gemini_call


class GenerateImageArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: UUID
    provider: ProviderEnum
    brief: str = Field(..., min_length=3, max_length=4000)
    platform_preset: PlatformPresetEnum
    logo_mode: LogoModeEnum = LogoModeEnum.none
    request_id: str = Field(..., min_length=1, max_length=REQUEST_ID_MAX_LENGTH)

    @field_validator("brief")
    @classmethod
    def strip_brief(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("must be at least 3 characters after trimming")
        if len(value) > 4000:
            raise ValueError("must be at most 4000 characters after trimming")
        return value

    @field_validator("request_id")
    @classmethod
    def strip_request_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        if len(value) > REQUEST_ID_MAX_LENGTH:
            raise ValueError(f"must be at most {REQUEST_ID_MAX_LENGTH} characters")
        return value


class GenerationStatusArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(..., min_length=1, max_length=REQUEST_ID_MAX_LENGTH)
    brand_id: UUID | None = None

    @field_validator("request_id")
    @classmethod
    def strip_request_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        if len(value) > REQUEST_ID_MAX_LENGTH:
            raise ValueError(f"must be at most {REQUEST_ID_MAX_LENGTH} characters")
        return value


def _normalize_aliases(arguments):
    if not isinstance(arguments, dict):
        return arguments
    normalized = dict(arguments)
    aliases = (
        ("brief", "prompt"),
        ("platform_preset", "preset"),
        ("request_id", "client_request_id"),
    )
    for canonical, alias in aliases:
        if canonical not in normalized and alias in normalized:
            normalized[canonical] = normalized.pop(alias)
    return normalized


def _validation_error(exc: ValidationError) -> dict:
    errors = exc.errors()
    first = errors[0] if errors else {}
    location = [part for part in first.get("loc", ()) if isinstance(part, str)]
    field = location[-1] if location else "request"
    kind = first.get("type", "")
    if kind == "missing":
        problem = f"{field} is required"
    elif kind == "extra_forbidden":
        problem = f"{field} is not supported"
    else:
        problem = f"{field} is invalid"
    return {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": (
                f"Invalid request: {problem}. Provide brand_id, provider, brief, "
                "platform_preset, logo_mode and request_id."
            ),
        }
    }


def _now():
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_timestamp(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _fingerprint(args: GenerateImageArguments) -> str:
    payload = {
        "brand_id": str(args.brand_id),
        "provider": args.provider.value,
        "brief": args.brief,
        "platform_preset": args.platform_preset.value,
        "logo_mode": args.logo_mode.value,
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _owned_brand(client, user_id: str, brand_id):
    result = (
        client.table("brands")
        .select("*")
        .eq("id", str(brand_id))
        .eq("owner_user_id", user_id)
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    return result.data


def _active_key(client, brand_id: str, provider: str):
    rows = (
        client.table("provider_keys")
        .select("id, vault_secret_id, provider, brand_id, is_active")
        .eq("brand_id", brand_id)
        .eq("provider", provider)
        .eq("is_active", True)
        .execute()
        .data
    )
    return rows[0] if rows else None


def _find_request(client, user_id: str, connection_id: str, request_id: str):
    result = (
        client.table("agent_generation_requests")
        .select("*")
        .eq("user_id", user_id)
        .eq("connection_id", connection_id)
        .eq("request_id", request_id)
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    return result.data


def _get_generation(client, generation_id):
    result = (
        client.table("generations")
        .select("*")
        .eq("id", str(generation_id))
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    return result.data


def _update_request(client, request_id, changes: dict, *, required: bool = False):
    try:
        client.table("agent_generation_requests").update(changes).eq(
            "id", str(request_id)
        ).execute()
    except Exception:
        logger.warning(
            "Failed to update agent generation request %s (required=%s)",
            request_id,
            required,
            exc_info=True,
        )
        if required:
            raise


def _safe_error(code: str | None, message: str | None = None):
    if code in ERROR_USER_MESSAGES:
        return code, ERROR_USER_MESSAGES[code]
    if code == "INTERNAL_ERROR":
        return "INTERNAL_ERROR", "Something went wrong. Please try again."
    if code == "UNCERTAIN":
        return (
            "UNCERTAIN",
            "The provider request was interrupted before its outcome was known. "
            "It will not be retried automatically.",
        )
    return (
        "PROVIDER_SERVER_ERROR",
        ERROR_USER_MESSAGES["PROVIDER_SERVER_ERROR"],
    )


def _not_found():
    return {"error": {"code": "GENERATION_NOT_FOUND", "message": "Generation not found"}}


def _resolve_request_state(client, request: dict, generation: dict, now: datetime) -> str:
    generation_status = generation.get("status")
    if generation_status == "succeeded":
        if request.get("state") != "succeeded":
            changes = {
                "state": "succeeded",
                "updated_at": _iso(now),
                "completed_at": generation.get("completed_at") or _iso(now),
            }
            _update_request(client, request["id"], changes)
            request.update(changes)
        return "succeeded"
    if generation_status == "failed":
        if request.get("state") != "failed":
            changes = {
                "state": "failed",
                "updated_at": _iso(now),
                "completed_at": generation.get("completed_at") or _iso(now),
            }
            _update_request(client, request["id"], changes)
            request.update(changes)
        return "failed"

    state = request.get("state")
    if state == "uncertain":
        return "uncertain"
    if state == "dispatched":
        dispatched_at = _parse_timestamp(request.get("dispatched_at"))
        if (
            dispatched_at is not None
            and (now - dispatched_at).total_seconds() > STALE_DISPATCH_SECONDS
        ):
            changes = {
                "state": "uncertain",
                "updated_at": _iso(now),
                "completed_at": _iso(now),
            }
            _update_request(client, request["id"], changes)
            request.update(changes)
            return "uncertain"
        return "pending"
    return "pending"


def _present(client, request: dict, generation: dict, brand_name: str, status: str | None = None) -> dict:
    if status is None:
        if generation.get("status") == "succeeded":
            status = "succeeded"
        elif generation.get("status") == "failed":
            status = "failed"
        elif request.get("state") == "uncertain":
            status = "uncertain"
        else:
            status = "pending"

    image_url = (
        generation_pipeline.build_public_image_url(generation.get("image_path"))
        if status == "succeeded"
        else None
    )
    download_filename = (
        generation_pipeline.derive_download_filename(
            image_url, generation, brand_name
        )
        if status == "succeeded"
        else None
    )
    error_code = None
    error_message = None
    if status == "failed":
        error_code, error_message = _safe_error(
            generation.get("error_code"), generation.get("error_message")
        )
    elif status == "uncertain":
        error_code, error_message = _safe_error("UNCERTAIN")

    return {
        "request_id": request["request_id"],
        "generation_id": generation["id"],
        "status": status,
        "brand_id": generation["brand_id"],
        "provider": generation["provider"],
        "model": generation["model"],
        "platform_preset": generation["platform_preset"],
        "width": generation["width"],
        "height": generation["height"],
        "logo_mode": generation["logo_mode"],
        "image_url": image_url,
        "download_filename": download_filename,
        "error_code": error_code,
        "error_message": error_message,
        "created_at": generation.get("created_at"),
        "completed_at": (
            generation.get("completed_at")
            if status == "succeeded"
            else request.get("completed_at")
            if status in ("failed", "uncertain")
            else None
        ),
    }


def _mark_request_terminal(
    client,
    request: dict,
    state: str,
    *,
    completed_at: str | None = None,
) -> None:
    now = _now()
    changes = {
        "state": state,
        "updated_at": _iso(now),
        "completed_at": completed_at or _iso(now),
    }
    try:
        _update_request(client, request["id"], changes)
    except Exception:
        logger.warning(
            "Could not finalize request state for generation %s",
            request.get("generation_id"),
            exc_info=True,
        )
    request.update(changes)


def _release(
    client, user_id: str, connection_id: str, request_id: str, reservation_id: str
) -> None:
    try:
        client.rpc(
            "release_agent_generation",
            {
                "p_user_id": user_id,
                "p_connection_id": connection_id,
                "p_request_id": request_id,
                "p_reservation_id": reservation_id,
            },
        ).execute()
    except Exception:
        logger.warning(
            "Failed to release non-dispatched generation request %s",
            request_id,
            exc_info=True,
        )


async def generate_image(user_id, connection_id, arguments):
    try:
        args = GenerateImageArguments.model_validate(_normalize_aliases(arguments))
    except ValidationError as exc:
        return _validation_error(exc)

    client = get_service_client()
    brand_id = str(args.brand_id)
    provider = args.provider.value
    brief = args.brief
    preset_id = args.platform_preset.value
    logo_mode = args.logo_mode.value
    request_id = args.request_id

    brand = _owned_brand(client, user_id, brand_id)
    if brand is None:
        return {"error": {"code": "BRAND_NOT_FOUND", "message": "Brand not found"}}

    fingerprint = _fingerprint(args)
    existing = _find_request(client, user_id, connection_id, request_id)
    if existing is not None:
        if existing.get("fingerprint") != fingerprint:
            return {
                "error": {
                    "code": "REQUEST_ID_CONFLICT",
                    "message": (
                        "This request_id was already used with different input. "
                        "Use a new request_id for a new Generation."
                    ),
                }
            }
        now = _now()
        updated_at = _parse_timestamp(existing.get("updated_at"))
        stale_pending = (
            existing["state"] == "pending"
            and updated_at is not None
            and (now - updated_at).total_seconds() > STALE_RESERVATION_SECONDS
        )
        if not stale_pending:
            generation = _get_generation(client, existing["generation_id"])
            if generation is None:
                return _not_found()
            _resolve_request_state(client, existing, generation, now)
            return _present(client, existing, generation, brand["name"])

    if logo_mode in ("watermark", "both") and not brand.get("logo_path"):
        return {
            "error": {
                "code": "LOGO_REQUIRED",
                "message": (
                    "This logo mode requires an uploaded brand logo. "
                    "Please upload a logo on the Settings page."
                ),
            }
        }

    active_key = _active_key(client, brand_id, provider)
    if active_key is None:
        web = settings.MCP_WEB_URL.rstrip("/")
        return {
            "error": {
                "code": "NO_ACTIVE_KEY",
                "message": (
                    f"No active {provider} key for this brand. Add or activate "
                    f"a key at {web}/{brand_id}/keys."
                ),
            }
        }

    now = _now()
    now_iso = _iso(now)
    preset_w, preset_h, _label = generation_pipeline.PLATFORM_PRESETS[preset_id]
    model = generation_pipeline.MODEL_FOR_PROVIDER[provider]
    reservation = (
        client.rpc(
            "reserve_agent_generation",
            {
                "p_user_id": user_id,
                "p_connection_id": connection_id,
                "p_request_id": request_id,
                "p_fingerprint": fingerprint,
                "p_brand_id": brand_id,
                "p_prompt": brief,
                "p_provider": provider,
                "p_model": model,
                "p_platform_preset": preset_id,
                "p_width": preset_w,
                "p_height": preset_h,
                "p_logo_mode": logo_mode,
                "p_now": now_iso,
            },
        )
        .execute()
        .data
    )
    if not isinstance(reservation, dict):
        return {"error": {"code": "INTERNAL_ERROR", "message": "Something went wrong. Please try again."}}

    reservation_status = reservation.get("status")
    if reservation_status == "conflict":
        return {
            "error": {
                "code": "REQUEST_ID_CONFLICT",
                "message": (
                    "This request_id was already used with different input. "
                    "Use a new request_id for a new Generation."
                ),
            }
        }
    if reservation_status == "replay":
        request = reservation["request"]
        generation = reservation["generation"]
        _resolve_request_state(client, request, generation, _now())
        return _present(client, request, generation, brand["name"])
    if reservation_status in ("unconfigured", "paused", "exhausted"):
        reset_at = reservation.get("allowance", {}).get("reset_at")
        reset_text = ""
        if reset_at:
            try:
                reset_text = f" It resets at {reset_at}."
            except Exception:
                reset_text = ""
        if reservation_status == "unconfigured":
            web = settings.MCP_WEB_URL.rstrip("/")
            return {
                "error": {
                    "code": "ALLOWANCE_NOT_CONFIGURED",
                    "message": (
                        "Agent generation allowance is not configured. Set a "
                        f"daily limit in Basar at {web}/account."
                    ),
                }
            }
        if reservation_status == "paused":
            web = settings.MCP_WEB_URL.rstrip("/")
            return {
                "error": {
                    "code": "ALLOWANCE_PAUSED",
                    "message": (
                        "Agent image generation is paused because the daily "
                        f"allowance is 0. Increase it in Basar at {web}/account."
                    ),
                }
            }
        return {
            "error": {
                "code": "ALLOWANCE_EXHAUSTED",
                "message": (
                    "The daily agent generation allowance is exhausted."
                    + reset_text
                ),
            }
        }
    if reservation_status != "reserved":
        return {"error": {"code": "INTERNAL_ERROR", "message": "Something went wrong. Please try again."}}

    request = reservation["request"]
    generation = reservation["generation"]
    dispatched = False

    def before_dispatch():
        nonlocal dispatched
        marked = (
            client.rpc(
                "mark_agent_generation_dispatched",
                {
                    "p_user_id": user_id,
                    "p_connection_id": connection_id,
                    "p_request_id": request_id,
                    "p_reservation_id": request["id"],
                    "p_now": _iso(_now()),
                },
            )
            .execute()
            .data
        )
        if marked is not True:
            raise RuntimeError("Generation reservation is not pending")
        dispatched = True

    openai_call, gemini_call = _provider_calls()
    try:
        row = await generation_pipeline.run_generation(
            client=client,
            generation_id=generation["id"],
            brand_id=brand_id,
            brand=brand,
            prompt=brief,
            provider=provider,
            preset_id=preset_id,
            logo_mode=logo_mode,
            active_key=active_key,
            secret_reader=_secret_reader,
            on_before_dispatch=before_dispatch,
            openai_call=openai_call,
            gemini_call=gemini_call,
        )
    except ProviderError as exc:
        if not dispatched:
            _release(client, user_id, connection_id, request_id, request["id"])
            code, message = _safe_error(exc.code, exc.user_message)
            return {"error": {"code": code, "message": message}}
        _mark_request_terminal(client, request, "failed")
        generation = _get_generation(client, generation["id"]) or {
            **generation,
            "status": "failed",
            "error_code": exc.code,
            "error_message": exc.user_message,
            "completed_at": _iso(_now()),
        }
        return _present(client, request, generation, brand["name"], status="failed")
    except Exception:
        if not dispatched:
            _release(client, user_id, connection_id, request_id, request["id"])
            return {
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Something went wrong. Please try again.",
                }
            }
        _mark_request_terminal(client, request, "failed")
        generation = _get_generation(client, generation["id"]) or {
            **generation,
            "status": "failed",
            "error_code": "INTERNAL_ERROR",
            "error_message": "Internal error",
            "completed_at": _iso(_now()),
        }
        return _present(client, request, generation, brand["name"], status="failed")

    completed_at = row.get("completed_at") or _iso(_now())
    _mark_request_terminal(client, request, "succeeded", completed_at=completed_at)
    return _present(client, request, row, brand["name"], status="succeeded")


def get_generation_status(user_id, connection_id, arguments):
    try:
        query = GenerationStatusArguments.model_validate(
            _normalize_aliases(arguments)
        )
    except ValidationError as exc:
        return _validation_error(exc)

    client = get_service_client()
    request = _find_request(client, user_id, connection_id, query.request_id)
    if request is None:
        return _not_found()
    generation = _get_generation(client, request["generation_id"])
    if generation is None:
        return _not_found()
    if query.brand_id is not None and str(query.brand_id) != str(generation["brand_id"]):
        return _not_found()
    brand = _owned_brand(client, user_id, generation["brand_id"])
    if brand is None:
        return _not_found()
    _resolve_request_state(client, request, generation, _now())
    return _present(client, request, generation, brand["name"])


def register():
    mcp.register_tool(
        "generate_image",
        "generate",
        "Generate one image for an owned Brand using the shared daily agent allowance. "
        "Send a unique request_id for each new brief; reuse it to recover a lost response.",
        GenerateImageArguments.model_json_schema(),
        generate_image,
    )
    mcp.register_tool(
        "get_generation_status",
        "generate",
        "Check a Generation requested by this Agent Connection without calling a provider.",
        GenerationStatusArguments.model_json_schema(),
        get_generation_status,
    )
