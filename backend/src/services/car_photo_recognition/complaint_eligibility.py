import enum
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from src.config import settings
from src.schemas.car_photo_recognition import (
    BBoxSchema,
    CarPhotoRecognitionCallbackPayload,
    DetectionSchema,
    PlateSchema,
)
from src.services.car_photo_recognition.plate_matcher import select_best_plate

VEHICLE_DETECTION_LABELS = frozenset({"vehicle", "car", "truck", "bus", "motorcycle"})
VEHICLE_CONTAINMENT_PADDING_RATIO = 0.05

DEFAULT_RETAKE_PHOTO_HINT = (
    "📷 Щоб зафіксувати скаргу на авто та повідомити охорону, зробіть фото трохи здалеку та з іншого ракурсу, "
    "щоб було видно авто повністю і місце, де воно стоїть."
)


class ComplaintPhotoRejectionReason(enum.StrEnum):
    INVALID_PAYLOAD = "invalid_payload"
    MISSING_IMAGE_DIMENSIONS = "missing_image_dimensions"
    NO_VEHICLE_DETECTED = "no_vehicle_detected"
    MISSING_PLATE_BBOX = "missing_plate_bbox"
    PLATE_TOO_LARGE = "plate_too_large"
    PLATE_NOT_ON_VEHICLE = "plate_not_on_vehicle"
    VEHICLE_TOO_CLOSE = "vehicle_too_close"


@dataclass(frozen=True)
class ComplaintPhotoMetrics:
    plate_width_ratio: float | None = None
    plate_area_ratio: float | None = None
    vehicle_area_ratio: float | None = None


@dataclass(frozen=True)
class ComplaintPhotoEligibility:
    is_eligible: bool
    reason: ComplaintPhotoRejectionReason | None = None
    hint_text: str | None = None
    metrics: ComplaintPhotoMetrics = field(default_factory=ComplaintPhotoMetrics)


def format_complaint_photo_hint(reason: ComplaintPhotoRejectionReason | None) -> str:
    """Return a Ukrainian hint explaining why the photo cannot be used for a complaint."""
    if reason in (
        ComplaintPhotoRejectionReason.PLATE_TOO_LARGE,
        ComplaintPhotoRejectionReason.VEHICLE_TOO_CLOSE,
    ):
        return (
            "📷 Фото зроблено занадто близько — не видно, де саме стоїть авто. "
            "Щоб зафіксувати скаргу на авто та повідомити охорону, зробіть фото трохи здалеку, "
            "щоб у кадрі було видно все авто та місце паркування."
        )
    if reason in (
        ComplaintPhotoRejectionReason.NO_VEHICLE_DETECTED,
        ComplaintPhotoRejectionReason.PLATE_NOT_ON_VEHICLE,
    ):
        return (
            "📷 На фото не видно самого автомобіля в контексті паркування. "
            "Щоб зафіксувати скаргу на авто та повідомити охорону, зробіть фото з іншого ракурсу, "
            "щоб у кадрі було видно все авто з номером та місце його розташування."
        )
    return DEFAULT_RETAKE_PHOTO_HINT


def _coerce_payload(
    payload: CarPhotoRecognitionCallbackPayload | dict[str, Any] | None,
) -> CarPhotoRecognitionCallbackPayload | None:
    if payload is None:
        return None
    if isinstance(payload, CarPhotoRecognitionCallbackPayload):
        return payload
    if isinstance(payload, dict):
        try:
            return CarPhotoRecognitionCallbackPayload.model_validate(payload)
        except ValidationError:
            return None
    return None


def _bbox_width(bbox: BBoxSchema) -> float:
    return max(0.0, bbox.x2 - bbox.x1)


def _bbox_height(bbox: BBoxSchema) -> float:
    return max(0.0, bbox.y2 - bbox.y1)


def _bbox_area(bbox: BBoxSchema) -> float:
    return _bbox_width(bbox) * _bbox_height(bbox)


def _is_vehicle_detection(detection: DetectionSchema) -> bool:
    return detection.label.lower() in VEHICLE_DETECTION_LABELS and _bbox_area(detection.bbox) > 0.0


def _plate_center_inside_vehicle(plate_bbox: BBoxSchema, vehicle_bbox: BBoxSchema) -> bool:
    center_x = (plate_bbox.x1 + plate_bbox.x2) / 2.0
    center_y = (plate_bbox.y1 + plate_bbox.y2) / 2.0
    pad_x = _bbox_width(vehicle_bbox) * VEHICLE_CONTAINMENT_PADDING_RATIO
    pad_y = _bbox_height(vehicle_bbox) * VEHICLE_CONTAINMENT_PADDING_RATIO
    return (
        (vehicle_bbox.x1 - pad_x) <= center_x <= (vehicle_bbox.x2 + pad_x)
        and (vehicle_bbox.y1 - pad_y) <= center_y <= (vehicle_bbox.y2 + pad_y)
    )


def _find_matching_vehicle(
    plate_bbox: BBoxSchema,
    vehicle_detections: list[DetectionSchema],
) -> DetectionSchema | None:
    matches = [
        det for det in vehicle_detections if _plate_center_inside_vehicle(plate_bbox, det.bbox)
    ]
    if not matches:
        return None
    # Pick the tightest enclosing vehicle box when multiple parked cars overlap in frame.
    return min(matches, key=lambda det: _bbox_area(det.bbox))


def _reject(
    reason: ComplaintPhotoRejectionReason,
    metrics: ComplaintPhotoMetrics | None = None,
) -> ComplaintPhotoEligibility:
    return ComplaintPhotoEligibility(
        is_eligible=False,
        reason=reason,
        hint_text=format_complaint_photo_hint(reason),
        metrics=metrics or ComplaintPhotoMetrics(),
    )


def evaluate_complaint_photo_eligibility(
    payload: CarPhotoRecognitionCallbackPayload | dict[str, Any] | None,
    *,
    plate: PlateSchema | None = None,
    max_plate_width_ratio: float | None = None,
    max_plate_area_ratio: float | None = None,
    max_vehicle_area_ratio: float | None = None,
) -> ComplaintPhotoEligibility:
    """
    Validate whether a recognized car photo provides enough framing/location context
    to be used for filing a guard complaint about an unregistered vehicle.

    Accepts either a parsed `CarPhotoRecognitionCallbackPayload` or raw `result_payload` dict
    stored on `CarPhotoRecognitionTask`.
    """
    parsed = _coerce_payload(payload)
    if parsed is None or parsed.status != "completed":
        return _reject(ComplaintPhotoRejectionReason.INVALID_PAYLOAD)

    if parsed.quality is None or parsed.quality.width <= 0 or parsed.quality.height <= 0:
        return _reject(ComplaintPhotoRejectionReason.MISSING_IMAGE_DIMENSIONS)

    vehicle_detections = [det for det in parsed.detections if _is_vehicle_detection(det)]
    if not vehicle_detections:
        return _reject(ComplaintPhotoRejectionReason.NO_VEHICLE_DETECTED)

    target_plate = plate if plate is not None else select_best_plate(parsed.plates)
    if target_plate is None or target_plate.bbox is None or _bbox_area(target_plate.bbox) <= 0.0:
        return _reject(ComplaintPhotoRejectionReason.MISSING_PLATE_BBOX)

    img_width = float(parsed.quality.width)
    img_area = float(parsed.quality.width * parsed.quality.height)

    plate_width_ratio = round(_bbox_width(target_plate.bbox) / img_width, 4)
    plate_area_ratio = round(_bbox_area(target_plate.bbox) / img_area, 4)

    width_limit = (
        settings.CAR_RECOGNITION_COMPLAINT_MAX_PLATE_WIDTH_RATIO
        if max_plate_width_ratio is None
        else max_plate_width_ratio
    )
    area_limit = (
        settings.CAR_RECOGNITION_COMPLAINT_MAX_PLATE_AREA_RATIO
        if max_plate_area_ratio is None
        else max_plate_area_ratio
    )
    vehicle_area_limit = (
        settings.CAR_RECOGNITION_COMPLAINT_MAX_VEHICLE_AREA_RATIO
        if max_vehicle_area_ratio is None
        else max_vehicle_area_ratio
    )

    if plate_width_ratio > width_limit or plate_area_ratio > area_limit:
        return _reject(
            ComplaintPhotoRejectionReason.PLATE_TOO_LARGE,
            ComplaintPhotoMetrics(
                plate_width_ratio=plate_width_ratio,
                plate_area_ratio=plate_area_ratio,
            ),
        )

    matched_vehicle = _find_matching_vehicle(target_plate.bbox, vehicle_detections)
    if matched_vehicle is None:
        return _reject(
            ComplaintPhotoRejectionReason.PLATE_NOT_ON_VEHICLE,
            ComplaintPhotoMetrics(
                plate_width_ratio=plate_width_ratio,
                plate_area_ratio=plate_area_ratio,
            ),
        )

    vehicle_area_ratio = round(_bbox_area(matched_vehicle.bbox) / img_area, 4)
    metrics = ComplaintPhotoMetrics(
        plate_width_ratio=plate_width_ratio,
        plate_area_ratio=plate_area_ratio,
        vehicle_area_ratio=vehicle_area_ratio,
    )

    if vehicle_area_ratio > vehicle_area_limit:
        return _reject(ComplaintPhotoRejectionReason.VEHICLE_TOO_CLOSE, metrics)

    return ComplaintPhotoEligibility(is_eligible=True, metrics=metrics)
