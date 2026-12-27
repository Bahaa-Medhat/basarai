import io
import logging
from urllib.parse import urlencode

from PIL import Image

from app.config import settings

logger = logging.getLogger(__name__)

MAX_LOGO_BYTES = 5 * 1024 * 1024
ALLOWED_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}


class LogoError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def process_logo(file_bytes: bytes) -> tuple[bytes, str, str]:
    if len(file_bytes) > MAX_LOGO_BYTES:
        raise LogoError("VALIDATION_ERROR", "File size exceeds 5 MB limit")

    try:
        img = Image.open(io.BytesIO(file_bytes))
        img.thumbnail((512, 512))
    except Exception as e:
        logger.warning(f"Image processing failed: {e}")
        raise LogoError("VALIDATION_ERROR", "Invalid or corrupted image file") from e

    if img.format not in ALLOWED_FORMATS:
        raise LogoError(
            "INVALID_FILE_TYPE", "Only PNG, JPG, and WebP images are accepted"
        )
    ext, mime_type = ALLOWED_FORMATS[img.format]

    output = io.BytesIO()
    img.save(output, format=img.format)
    return output.getvalue(), ext, mime_type


def logo_storage_path(brand_id, ext: str) -> str:
    return f"brands/{brand_id}/logo.{ext}"


def build_logo_url(logo_path: str | None, updated_at: str | None = None) -> str | None:
    if logo_path is None:
        return None
    logo_url = (
        f"{settings.SUPABASE_URL}/storage/v1/object/public/"
        f"{settings.STORAGE_BUCKET}/{logo_path}"
    )
    if updated_at:
        return f"{logo_url}?{urlencode({'v': updated_at})}"
    return logo_url
