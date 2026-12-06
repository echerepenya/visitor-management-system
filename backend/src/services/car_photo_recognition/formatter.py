from typing import Optional

from src.schemas.car_photo_recognition import (
    CarPhotoRecognitionCallbackPayload,
    ImageQualitySchema,
    PlateSchema,
)
from src.services.car_photo_recognition.plate_matcher import extract_normalized_plate_text

MANUAL_SEARCH_HINT = (
    "✍️ Введіть номер авто вручну повідомленням у чат, "
    "щоб перевірити його звичайним способом."
)


def _format_confidence_pct(confidence: float) -> str:
    return f"{confidence * 100:.1f}%"


def _format_threshold_pct(min_confidence: float) -> str:
    pct = min_confidence * 100
    if pct.is_integer():
        return f"{int(pct)}%"
    return f"{pct:.1f}%"


def _format_quality_hint(quality: Optional[ImageQualitySchema]) -> Optional[str]:
    if not quality:
        return None
    if quality.is_blurry and quality.is_too_dark:
        return "💡 Фото розмите та занадто темне — спробуйте зробити чіткіше фото за кращого освітлення."
    if quality.is_blurry:
        return "💡 Фото розмите — спробуйте зробити чіткіше фото."
    if quality.is_too_dark:
        return "💡 Фото занадто темне — спробуйте зробити фото за кращого освітлення."
    return None


def format_recognition_timeout_message() -> str:
    return (
        "⏱ Сервіс розпізнавання зараз недоступний або не відповів вчасно.\n"
        f"{MANUAL_SEARCH_HINT}"
    )


def format_recognition_fallback_message(
    payload: CarPhotoRecognitionCallbackPayload,
    *,
    best_plate: Optional[PlateSchema],
    min_confidence: float,
    include_diagnostics: bool = True,
) -> str:
    """
    Formats non-recognized outcomes (worker failure, no vehicle, low confidence / missing plate)
    and instructs the user to perform a manual plate search via regular chat message.
    """
    # Worker failure
    if payload.status == "failed":
        lines = ["⚠️ Не вдалося розпізнати фото через помилку сервісу розпізнавання."]
        if payload.error and include_diagnostics:
            short_error = payload.error.strip().splitlines()[0][:200]
            lines.append(f"Причина: {short_error}")
        lines.append(MANUAL_SEARCH_HINT)
        return "\n".join(lines)

    # No vehicle detected
    if not payload.has_vehicle:
        return (
            "🚗 На фото не виявлено автомобіля.\n"
            f"{MANUAL_SEARCH_HINT}"
        )

    # Vehicle detected, but plate missing or below confidence threshold
    lines = ["🚘 Авто виявлено, але номер не вдалося впевнено розпізнати."]
    if best_plate is not None and include_diagnostics:
        candidate_text = extract_normalized_plate_text(best_plate)
        conf_pct = _format_confidence_pct(best_plate.confidence)
        threshold_pct = _format_threshold_pct(min_confidence)
        lines.append(
            f"Найкращий кандидат: {candidate_text} ({conf_pct}), нижче порогу {threshold_pct}."
        )

    quality_hint = _format_quality_hint(payload.quality)
    if quality_hint:
        lines.append(quality_hint)

    lines.append(MANUAL_SEARCH_HINT)
    return "\n".join(lines)
