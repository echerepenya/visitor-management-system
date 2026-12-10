from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class CarComplaintPreviewRequest(BaseModel):
    telegram_id: int
    task_id: str = Field(..., min_length=1, max_length=64)


class CarComplaintPreviewResponse(BaseModel):
    allowed: bool = True
    plate_number: str
    already_reported: bool = False
    already_reported_by_me: bool = False
    existing_complaint_id: int | None = None
    reported_at: datetime | None = None
    reports_count: int = 0


class CarComplaintCreateRequest(BaseModel):
    telegram_id: int
    task_id: str = Field(..., min_length=1, max_length=64)


class CarComplaintCreateResponse(BaseModel):
    outcome: Literal["created", "already_reported"]
    complaint_id: int
    plate_number: str
    reported_at: datetime
    reports_count: int
    supporter_added: bool = False
    s3_key: str | None = None
