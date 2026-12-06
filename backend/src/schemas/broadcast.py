from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from src.models.broadcast import BroadcastStatus


class BroadcastPreviewRequest(BaseModel):
    telegram_id: int


class BroadcastPreviewResponse(BaseModel):
    allowed: bool = True
    recipients_count: int
    is_admin: bool
    is_superadmin: bool


class BroadcastCreateRequest(BaseModel):
    telegram_id: int
    text: str = Field(..., min_length=1)


class BroadcastCreateResponse(BaseModel):
    id: int
    status: BroadcastStatus
    total_recipients: int


class BroadcastDeliveryItem(BaseModel):
    recipient_telegram_id: int
    message_id: int


class BroadcastStatusUpdateRequest(BaseModel):
    status: BroadcastStatus
    sent_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    deliveries: Optional[list[BroadcastDeliveryItem]] = None


class BroadcastStatusUpdateResponse(BaseModel):
    id: int
    status: BroadcastStatus
    total_recipients: int
    sent_count: int
    failed_count: int
    completed_at: Optional[datetime] = None


class BroadcastDeleteRequest(BaseModel):
    telegram_id: int


class BroadcastDeleteResponse(BaseModel):
    id: int
    status: str
    total_to_delete: int


class BroadcastDeleteStatusUpdateRequest(BaseModel):
    deleted_count: int = Field(default=0, ge=0)
    delete_failed_count: int = Field(default=0, ge=0)
    deleted_recipient_ids: list[int] = Field(default_factory=list)


class BroadcastDeleteStatusUpdateResponse(BaseModel):
    id: int
    deleted_count: int
    delete_failed_count: int
    deleted_at: Optional[datetime] = None
