"""Read-only MCP views of the same terminal history served to the web app."""

from base64 import b64encode
from io import BytesIO
from uuid import UUID

from PIL import Image
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from app import mcp
from app.config import settings
from app.core.auth import User
from app.routers import generations
from app.services.error_mapping import ERROR_USER_MESSAGES


class HistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_id: UUID
    cursor: str | None = None


def public_item(item):
    data = item.model_dump(
        exclude={"error_code", "error_message", "provider_request_id"}
    )
    if item.status == "failed":
        data.update(
            image_url=None, error_message="Generation failed. No image is available."
        )
        code = getattr(item, "error_code", None)
        if code in ERROR_USER_MESSAGES:
            data.update(error_code=code, error_message=ERROR_USER_MESSAGES[code])
    return data


async def list_generations(user_id, connection_id, arguments):
    query = HistoryQuery.model_validate(arguments)
    page = await generations.list_generation_history(
        query.brand_id,
        User(id=user_id, email=""),
        provider=None,
        status=None,
        cursor=query.cursor,
    )
    return {
        "items": [public_item(item) for item in page.items],
        "next_cursor": page.next_cursor,
        "page_size": page.page_size,
    }


class DetailQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_id: UUID
    generation_id: UUID


def preview_image(path):
    content = (
        generations.get_service_client()
        .storage.from_(settings.STORAGE_BUCKET)
        .download(path)
    )
    with Image.open(BytesIO(content)) as image:
        image.thumbnail((512, 512))
        output = BytesIO()
        image.save(output, "PNG")
    return {
        "type": "image",
        "mimeType": "image/png",
        "data": b64encode(output.getvalue()).decode("ascii"),
    }


async def get_generation(user_id, connection_id, arguments):
    query = DetailQuery.model_validate(arguments)
    detail = await generations.get_generation_detail(
        query.brand_id, query.generation_id, User(id=user_id, email="")
    )
    data = public_item(detail)
    if detail.status == "succeeded" and detail.image_url:
        prefix = f"{settings.SUPABASE_URL}/storage/v1/object/public/{settings.STORAGE_BUCKET}/"
        path = detail.image_url.removeprefix(prefix)
        if path == f"brands/{query.brand_id}/generations/{query.generation_id}.png":
            try:
                preview = await run_in_threadpool(preview_image, path)
            except Exception:  # noqa: BLE001
                # A storage or decoder failure must not hide the saved link.
                return data
            return mcp.ToolContent(data=data, blocks=[preview])
    return data


def register():
    mcp.register_tool(
        "get_generation",
        "read",
        "Retrieve a completed Generation and its saved image.",
        DetailQuery.model_json_schema(),
        get_generation,
    )
    mcp.register_tool(
        "list_generations",
        "read",
        "Browse completed Generations newest first. Pass next_cursor as cursor for older results.",
        HistoryQuery.model_json_schema(),
        list_generations,
    )
