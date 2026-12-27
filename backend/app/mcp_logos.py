"""Modify Brand logos through MCP."""

import logging
from base64 import b64decode
from binascii import Error as BinasciiError
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import mcp
from app.config import settings
from app.core.supabase import get_service_client
from app.services.logos import (
    LogoError,
    build_logo_url,
    logo_storage_path,
    process_logo,
)

logger = logging.getLogger(__name__)


class UploadLogoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_id: UUID
    expected_revision: str = Field(min_length=1)
    image_base64: str = Field(
        min_length=1,
        description="Base64-encoded image content (PNG, JPEG or WebP). Never a file path.",
    )
    mime_type: str | None = Field(
        default=None,
        description="Optional MIME type hint. The actual image format is validated from content.",
    )


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _decode_image(value: str) -> bytes:
    content = value.strip()
    if content.startswith("data:"):
        header, separator, content = content.partition(",")
        if not separator or not header.endswith(";base64"):
            raise LogoError(
                "VALIDATION_ERROR",
                "Image content must be base64-encoded image data",
            )
    try:
        return b64decode("".join(content.split()), validate=True)
    except (BinasciiError, ValueError):
        raise LogoError(
            "VALIDATION_ERROR", "Image content must be base64-encoded image data"
        ) from None


def _find_brand(client, user_id: str, brand_id: str):
    rows = (
        client.table("brands")
        .select("id,name,logo_path,updated_at,created_at")
        .eq("id", brand_id)
        .eq("owner_user_id", user_id)
        .execute()
        .data
    )
    return rows[0] if rows else None


def upload_logo(user_id, connection_id, arguments):
    try:
        request = UploadLogoRequest.model_validate(arguments)
    except ValidationError:
        return _error(
            "VALIDATION_ERROR",
            "Provide brand_id, expected_revision and base64 image content, not a local path.",
        )

    brand_id = str(request.brand_id)
    client = get_service_client()
    brand = _find_brand(client, user_id, brand_id)
    if not brand:
        return _error("BRAND_NOT_FOUND", "Brand not found")
    if brand.get("updated_at") != request.expected_revision:
        return _error(
            "REVISION_CONFLICT",
            "Brand has changed since this revision. Read the Brand again and retry.",
        )

    try:
        content = _decode_image(request.image_base64)
        processed, ext, mime_type = process_logo(content)
    except LogoError as e:
        return _error(e.code, e.message)

    path = logo_storage_path(brand_id, ext)
    old_path = brand.get("logo_path")
    revision = datetime.now(UTC).isoformat()
    updated = (
        client.table("brands")
        .update({"logo_path": path, "updated_at": revision})
        .eq("id", brand_id)
        .eq("owner_user_id", user_id)
        .eq("updated_at", request.expected_revision)
        .execute()
    )
    if not updated.data:
        return _error(
            "REVISION_CONFLICT",
            "Brand has changed since this revision. Read the Brand again and retry.",
        )
    updated_row = updated.data[0]
    revision = updated_row.get("updated_at", revision)

    bucket = client.storage.from_(settings.STORAGE_BUCKET)
    try:
        bucket.upload(
            path, processed, {"content-type": mime_type, "upsert": "true"}
        )
    except Exception:
        logger.exception("MCP logo upload failed for brand %s", brand_id)
        try:
            client.table("brands").update(
                {"logo_path": old_path, "updated_at": brand["updated_at"]}
            ).eq("id", brand_id).eq("owner_user_id", user_id).eq(
                "updated_at", revision
            ).execute()
        except Exception:  # noqa: BLE001
            logger.warning("Failed to restore logo pointer for brand %s", brand_id)
        return _error("STORAGE_ERROR", "Could not store the logo. Please try again.")

    if old_path and old_path != path:
        try:
            bucket.remove([old_path])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Failed to delete old logo {old_path}: {e}")

    return {
        "brand_id": brand_id,
        "has_logo": True,
        "revision": revision,
        "logo_url": build_logo_url(path, revision),
    }


def register_tools():
    mcp.register_tool(
        "upload_logo",
        "modify",
        "Upload an image as the Brand logo for watermarking. Requires current revision.",
        UploadLogoRequest.model_json_schema(),
        upload_logo,
    )
