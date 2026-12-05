from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class BBoxSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    x1: float
    y1: float
    x2: float
    y2: float


class ImageQualitySchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    width: int
    height: int
    blur_score: float
    is_blurry: bool
    brightness_mean: float
    is_too_dark: bool


class DetectionSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str
    confidence: float
    bbox: BBoxSchema


class PlateSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    raw_text: Optional[str] = None
    normalized_text: Optional[str] = None
    is_valid_ua_plate: bool = False
    confidence: float
    region: Optional[str] = None
    region_confidence: Optional[float] = None
    bbox: Optional[BBoxSchema] = None


class CarPhotoRecognitionCallbackPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task_id: str
    phash: Optional[str] = None
    has_vehicle: bool = False
    has_plate: bool = False
    quality: Optional[ImageQualitySchema] = None
    detections: list[DetectionSchema] = Field(default_factory=list)
    plates: list[PlateSchema] = Field(default_factory=list)
    processing_time_ms: Optional[int] = None
    status: Literal["completed", "failed"]
    error: Optional[str] = None
