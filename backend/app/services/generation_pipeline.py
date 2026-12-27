import asyncio
import logging
from datetime import datetime, timezone

from app.config import settings
from app.services.error_mapping import ERROR_USER_MESSAGES, classify_provider_error
from app.services.postprocess import resize_to_preset
from app.services.presets import (
    MODEL_FOR_PROVIDER,
    PLATFORM_PRESETS,
    PRESET_TO_ASPECT_RATIO,
    build_download_filename,
)
from app.services.prompt_composer import (
    BrandContext,
    build_platform_context,
    compose_full_prompt,
)
from app.services.providers import gemini_image, openai_image
from app.services.providers.base import ProviderError, ProviderResult
from app.services.providers.gemini_image import gemini_generate
from app.services.providers.openai_image import openai_generate
from app.services.watermark import apply_watermark

_ORIGINAL_OPENAI_GENERATE = openai_generate
_ORIGINAL_GEMINI_GENERATE = gemini_generate

logger = logging.getLogger(__name__)

PROVIDER_TIMEOUT_SECONDS = 120.0


def build_public_image_url(image_path: str | None) -> str | None:
    if not image_path:
        return None
    return (
        f"{settings.SUPABASE_URL}/storage/v1/object/public/"
        f"{settings.STORAGE_BUCKET}/{image_path}"
    )


def derive_download_filename(
    image_url: str | None, row: dict, brand_name: str
) -> str | None:
    if not image_url or not row.get("completed_at"):
        return None
    completed_at = row["completed_at"]
    if isinstance(completed_at, str):
        completed_at = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
    return build_download_filename(
        brand_name=brand_name,
        preset_identifier=row["platform_preset"],
        completed_at=completed_at,
    )


def get_brand_kit_context(client, brand_id, brand_name: str) -> BrandContext | None:
    result = (
        client.table("brand_kits")
        .select("tagline, tone, audience, colors, avoid_words, status")
        .eq("brand_id", str(brand_id))
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    row = result.data
    if row.get("status") != "complete":
        return None
    return BrandContext(
        name=brand_name,
        tagline=row.get("tagline"),
        tone=row.get("tone"),
        audience=row.get("audience"),
        colors=row.get("colors") or [],
        avoid_words=row.get("avoid_words"),
    )


def mark_generation_failed(client, generation_id, code: str, message: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    client.table("generations").update(
        {
            "status": "failed",
            "error_code": code,
            "error_message": (message or "")[:1000],
            "completed_at": now,
        }
    ).eq("id", str(generation_id)).execute()


async def run_generation(
    *,
    client,
    generation_id,
    brand_id,
    brand: dict,
    prompt: str,
    provider: str,
    preset_id: str,
    logo_mode: str,
    active_key: dict,
    secret_reader,
    brand_context_loader=None,
    on_before_dispatch=None,
    openai_call=None,
    gemini_call=None,
) -> dict:
    """Execute a reserved Generation through the shared web/MCP pipeline."""
    if openai_call is None or openai_call is _ORIGINAL_OPENAI_GENERATE:
        if openai_generate is not _ORIGINAL_OPENAI_GENERATE:
            openai_call = openai_generate
        elif openai_image.openai_generate is not _ORIGINAL_OPENAI_GENERATE:
            openai_call = openai_image.openai_generate
        else:
            openai_call = openai_call or openai_generate
    if gemini_call is None or gemini_call is _ORIGINAL_GEMINI_GENERATE:
        if gemini_generate is not _ORIGINAL_GEMINI_GENERATE:
            gemini_call = gemini_generate
        elif gemini_image.gemini_generate is not _ORIGINAL_GEMINI_GENERATE:
            gemini_call = gemini_image.gemini_generate
        else:
            gemini_call = gemini_call or gemini_generate

    brand_name = brand["name"]
    brand_has_logo = bool(brand.get("logo_path"))
    preset_w, preset_h, _label = PLATFORM_PRESETS[preset_id]
    aspect_ratio = PRESET_TO_ASPECT_RATIO[preset_id]
    resolved_model = MODEL_FOR_PROVIDER[provider]
    dispatched = False

    try:
        platform = build_platform_context(
            preset_id=preset_id,
            width=preset_w,
            height=preset_h,
            aspect_ratio=aspect_ratio,
        )
        if brand_context_loader is not None:
            brand_context = brand_context_loader()
        else:
            brand_context = get_brand_kit_context(client, brand_id, brand_name)
        full_prompt = compose_full_prompt(
            user_prompt=prompt,
            brand_context=brand_context,
            platform=platform,
            logo_mode=logo_mode,
            brand_has_logo=brand_has_logo,
        )

        api_key = secret_reader(active_key["vault_secret_id"])
        if not api_key:
            raise ProviderError(
                "INVALID_KEY", ERROR_USER_MESSAGES["INVALID_KEY"]
            )

        if on_before_dispatch is not None:
            on_before_dispatch()
        else:
            client.table("generations").update({"status": "processing"}).eq(
                "id", str(generation_id)
            ).execute()
        dispatched = True

        try:
            if provider == "openai":
                result: ProviderResult = await asyncio.wait_for(
                    openai_call(
                        api_key=api_key,
                        prompt=full_prompt,
                        width=preset_w,
                        height=preset_h,
                        model=resolved_model,
                    ),
                    timeout=PROVIDER_TIMEOUT_SECONDS,
                )
            else:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        gemini_call,
                        api_key=api_key,
                        prompt=full_prompt,
                        aspect_ratio=aspect_ratio,
                        model=resolved_model,
                    ),
                    timeout=PROVIDER_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError as exc:
            raise ProviderError(
                "TIMEOUT",
                "The request took too long to complete. Please try again.",
            ) from exc
        except ProviderError:
            raise
        except Exception as exc:
            code, user_msg = classify_provider_error(exc)
            raise ProviderError(code, user_msg) from exc

        image_bytes = resize_to_preset(result.image_bytes, preset_w, preset_h)

        if logo_mode in ("watermark", "both") and brand_has_logo:
            logo_bytes = client.storage.from_(settings.STORAGE_BUCKET).download(
                brand["logo_path"]
            )
            image_bytes = apply_watermark(image_bytes, logo_bytes)

        image_path = f"brands/{brand_id}/generations/{generation_id}.png"
        client.storage.from_(settings.STORAGE_BUCKET).upload(
            image_path,
            image_bytes,
            {"content-type": "image/png", "upsert": "false"},
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        updated = (
            client.table("generations")
            .update(
                {
                    "status": "succeeded",
                    "image_path": image_path,
                    "provider_request_id": result.request_id,
                    "completed_at": now_iso,
                }
            )
            .eq("id", str(generation_id))
            .execute()
        )

        try:
            client.table("provider_keys").update({"last_used_at": now_iso}).eq(
                "id", active_key["id"]
            ).execute()
        except Exception:
            logger.warning(
                "Failed to update last_used_at for key %s (non-critical)",
                active_key["id"],
            )

        row = updated.data[0] if updated.data else None
        if row is None:
            try:
                row = (
                    client.table("generations")
                    .select("*")
                    .eq("id", str(generation_id))
                    .maybe_single()
                    .execute()
                    .data
                )
            except Exception:
                logger.warning(
                    "Failed to re-fetch generation %s after success update",
                    generation_id,
                )
        if row is None:
            logger.error(
                "No row data for succeeded generation %s brand_id=%s; constructing minimal row",
                generation_id,
                brand_id,
            )
            row = {
                "id": str(generation_id),
                "brand_id": str(brand_id),
                "prompt": prompt,
                "provider": provider,
                "model": resolved_model,
                "platform_preset": preset_id,
                "width": preset_w,
                "height": preset_h,
                "logo_mode": logo_mode,
                "status": "succeeded",
                "image_path": image_path,
                "error_code": None,
                "error_message": None,
                "created_at": now_iso,
                "completed_at": now_iso,
            }
        logger.info(
            "generate success generation_id=%s brand_id=%s",
            generation_id,
            brand_id,
        )
        return row

    except ProviderError as exc:
        if dispatched:
            mark_generation_failed(
                client, generation_id, exc.code, exc.user_message
            )
        raise
    except Exception:
        logger.exception(
            "generate pipeline unexpected error generation_id=%s brand_id=%s",
            generation_id,
            brand_id,
        )
        if dispatched:
            mark_generation_failed(
                client, generation_id, "INTERNAL_ERROR", "Internal error"
            )
        raise
