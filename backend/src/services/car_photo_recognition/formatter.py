from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from src.config import settings
from src.schemas.car_photo_recognition import (
    CarPhotoRecognitionCallbackPayload,
    ImageQualitySchema,
    PlateSchema,
)
from src.services.car_photo_recognition.plate_matcher import (
    PlateLookupResult,
    PlateMatchKind,
    extract_normalized_plate_text,
)


def _format_local_datetime(dt: datetime) -> str:
    local_dt = dt.astimezone(ZoneInfo(settings.TZ))
    return local_dt.strftime("%d.%m.%Y %H:%M")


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


def _append_processing_time(lines: list[str], processing_time_ms: Optional[int]) -> list[str]:
    if processing_time_ms is not None:
        lines.append(f"⏱ {processing_time_ms} мс")
    return lines


def format_recognition_timeout_message() -> str:
    return "⏱ Час очікування аналізу фото вичерпано. Спробуйте надіслати фото ще раз пізніше."


def format_recognition_result_message(
    payload: CarPhotoRecognitionCallbackPayload,
    *,
    best_plate: Optional[PlateSchema],
    lookup_result: Optional[PlateLookupResult],
    min_confidence: float,
    include_diagnostics: bool = True,
) -> str:
    """
    Formats the car photo recognition result for Telegram without exposing unnecessary PII.
    `include_diagnostics` can be disabled when exposing this flow to regular residents.
    """
    # Scenario 4: Worker failure
    if payload.status == "failed":
        lines = ["❌ Не вдалося обробити фото."]
        if payload.error:
            short_error = payload.error.strip().splitlines()[0][:200]
            lines.append(f"Причина: {short_error}")
        return "\n".join(_append_processing_time(lines, payload.processing_time_ms))

    # Scenario 3: No vehicle detected
    if not payload.has_vehicle:
        lines = ["🚗 На фото не виявлено автомобіля."]
        return "\n".join(_append_processing_time(lines, payload.processing_time_ms))

    # Scenario 1: Vehicle detected and plate recognized with high confidence
    if best_plate is not None and best_plate.confidence >= min_confidence and lookup_result is not None:
        plate_text = lookup_result.normalized_plate or extract_normalized_plate_text(best_plate)
        conf_pct = _format_confidence_pct(best_plate.confidence)
        lines = [f"🚘 Номер: {plate_text} (точність: {conf_pct})"]

        if lookup_result.match_kind == PlateMatchKind.RESIDENT:
            lines.append("✅ Авто зареєстроване в базі ЖК.")
        elif lookup_result.match_kind == PlateMatchKind.ACTIVE_PASS:
            if lookup_result.valid_until:
                until_str = _format_local_datetime(lookup_result.valid_until)
                lines.append(f"✅ Є активна перепустка (дійсна до {until_str}).")
            else:
                lines.append("✅ Є активна перепустка.")
        elif lookup_result.match_kind == PlateMatchKind.ACTIVE_PARKING:
            lines.append("✅ Є активна перепустка на гостьову парковку.")
        elif lookup_result.match_kind == PlateMatchKind.COMPLETED_PASS:
            if lookup_result.completed_at:
                completed_str = _format_local_datetime(lookup_result.completed_at)
                lines.append(f"✅ Є пропуск гостя (пропущено {completed_str}).")
            else:
                lines.append("✅ Є пропуск гостя.")
        else:
            lines.append("⚠️ Авто відсутнє в базі та активних перепустках.")

        return "\n".join(_append_processing_time(lines, payload.processing_time_ms))

    # Scenario 2: Vehicle detected, but plate missing or below confidence threshold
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

    return "\n".join(_append_processing_time(lines, payload.processing_time_ms))
