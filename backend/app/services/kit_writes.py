from datetime import datetime, timezone

from app.models.kit import KitAnswers
from app.services.kit_summary import KitStatusEnum, derive_status, derive_summary


def kit_fields(
    brand_name: str,
    answers: KitAnswers,
    existing: dict | None,
    now: datetime | None = None,
) -> dict:
    tone = answers.tone.value if answers.tone else None
    status = derive_status(
        tagline=answers.tagline,
        tone=tone,
        audience=answers.audience,
        colors=answers.colors,
        avoid_words=answers.avoid_words,
    )
    summary = derive_summary(
        brand_name=brand_name,
        tagline=answers.tagline,
        tone=tone,
        audience=answers.audience,
        colors=answers.colors,
        avoid_words=answers.avoid_words,
    )
    if status == KitStatusEnum.complete:
        if (
            existing
            and existing.get("status") == KitStatusEnum.complete.value
            and existing.get("completed_at") is not None
        ):
            completed_at = existing["completed_at"]
        else:
            completed_at = (now or datetime.now(timezone.utc)).isoformat()
    else:
        completed_at = None
    return {
        "tagline": answers.tagline,
        "tone": tone,
        "audience": answers.audience,
        "colors": answers.colors,
        "avoid_words": answers.avoid_words,
        "summary": summary,
        "status": status.value,
        "completed_at": completed_at,
    }
