import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from src.models.broadcast import BroadcastDelivery, BroadcastMessage, BroadcastStatus
from src.models.user import User, UserRole
from src.schemas.broadcast import BroadcastDeliveryItem
from src.services.users import log_user_activity

logger = logging.getLogger(__name__)

MAX_BROADCAST_TEXT_LENGTH = 3800
TELEGRAM_DELETE_WINDOW_HOURS = 48
VMS_STREAM_NAME = "vms_stream"


def can_send_broadcast(user: User | None) -> bool:
    if not user or user.is_deleted:
        return False
    return bool(user.is_superadmin) or (user.role == UserRole.GUARD and bool(user.is_admin))


async def get_authorized_broadcast_sender(db: AsyncSession, telegram_id: int) -> User:
    stmt = select(User).where(User.telegram_id == telegram_id)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not can_send_broadcast(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Guard admin access required",
        )
    return user


async def count_broadcast_recipients(db: AsyncSession) -> int:
    stmt = select(func.count(User.id)).where(
        User.is_deleted.is_(False),
        User.telegram_id.is_not(None),
    )
    count = await db.scalar(stmt)
    return int(count or 0)


async def get_broadcast_recipient_telegram_ids(db: AsyncSession) -> list[int]:
    stmt = (
        select(User.telegram_id)
        .where(
            User.is_deleted.is_(False),
            User.telegram_id.is_not(None),
        )
        .order_by(User.id)
    )
    result = await db.execute(stmt)
    raw_ids = result.scalars().all()
    return list(dict.fromkeys(int(tg_id) for tg_id in raw_ids if tg_id is not None))


async def create_and_enqueue_broadcast(
    *,
    db: AsyncSession,
    redis: Redis,
    sender: User,
    text: str,
) -> BroadcastMessage:
    cleaned_text = text.strip()
    if not cleaned_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Broadcast text cannot be empty",
        )
    if len(cleaned_text) > MAX_BROADCAST_TEXT_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Broadcast text exceeds {MAX_BROADCAST_TEXT_LENGTH} characters",
        )

    recipient_ids = await get_broadcast_recipient_telegram_ids(db)
    now = datetime.now(timezone.utc)

    broadcast = BroadcastMessage(
        sender_id=sender.id,
        text=cleaned_text,
        status=BroadcastStatus.PENDING if recipient_ids else BroadcastStatus.COMPLETED,
        total_recipients=len(recipient_ids),
        sent_count=0,
        failed_count=0,
        completed_at=None if recipient_ids else now,
    )
    db.add(broadcast)
    await db.commit()
    await db.refresh(broadcast)

    if recipient_ids:
        event_data = {
            "event": "guard_broadcast",
            "broadcast_id": broadcast.id,
            "sender_telegram_id": sender.telegram_id,
            "text": broadcast.text,
            "recipient_telegram_ids": recipient_ids,
        }
        try:
            await redis.xadd(VMS_STREAM_NAME, {"payload": json.dumps(event_data)})
        except Exception as exc:
            logger.error("Failed to enqueue broadcast %s to Redis stream: %s", broadcast.id, exc)
            broadcast.status = BroadcastStatus.FAILED
            broadcast.completed_at = datetime.now(timezone.utc)
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Failed to enqueue broadcast delivery",
            ) from exc

    await log_user_activity(
        db,
        sender.id,
        "broadcast_created",
        {
            "broadcast_id": broadcast.id,
            "total_recipients": broadcast.total_recipients,
        },
    )

    return broadcast


async def update_broadcast_status(
    *,
    db: AsyncSession,
    broadcast_id: int,
    status_value: BroadcastStatus,
    sent_count: int,
    failed_count: int,
    deliveries: list[BroadcastDeliveryItem] | None = None,
) -> BroadcastMessage:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broadcast not found",
        )

    broadcast.status = status_value
    broadcast.sent_count = sent_count
    broadcast.failed_count = failed_count
    if status_value in (BroadcastStatus.COMPLETED, BroadcastStatus.FAILED):
        broadcast.completed_at = datetime.now(timezone.utc)

    if deliveries:
        rows = [
            {
                "broadcast_id": broadcast_id,
                "recipient_telegram_id": item.recipient_telegram_id,
                "message_id": item.message_id,
            }
            for item in deliveries
        ]
        stmt = (
            pg_insert(BroadcastDelivery)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_broadcast_deliveries_broadcast_recipient")
        )
        await db.execute(stmt)

    await db.commit()
    await db.refresh(broadcast)
    return broadcast


async def request_broadcast_deletion(
    *,
    db: AsyncSession,
    redis: Redis,
    broadcast_id: int,
    requester: User,
) -> tuple[BroadcastMessage, int]:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Розсилку не знайдено.",
        )

    if broadcast.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Розсилку вже видалено.",
        )

    if broadcast.delete_requested_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Видалення розсилки вже виконується.",
        )

    if broadcast.status in (BroadcastStatus.PENDING, BroadcastStatus.IN_PROGRESS):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Дочекайтесь завершення розсилки перед видаленням.",
        )

    now = datetime.now(timezone.utc)
    created_at = broadcast.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if now - created_at >= timedelta(hours=TELEGRAM_DELETE_WINDOW_HOURS):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Минуло більше 48 годин — Telegram не дозволяє видаляти ці повідомлення.",
            )

    deliveries_stmt = (
        select(BroadcastDelivery)
        .where(
            BroadcastDelivery.broadcast_id == broadcast_id,
            BroadcastDelivery.deleted_at.is_(None),
        )
        .order_by(BroadcastDelivery.id)
    )
    deliveries = list((await db.execute(deliveries_stmt)).scalars().all())

    broadcast.delete_requested_at = now
    broadcast.deleted_by = requester.id

    if not deliveries:
        broadcast.deleted_at = now
        broadcast.deleted_count = 0
        broadcast.delete_failed_count = 0
        await db.commit()
        await db.refresh(broadcast)
        await log_user_activity(
            db,
            requester.id,
            "broadcast_delete_requested",
            {"broadcast_id": broadcast.id, "total_to_delete": 0},
        )
        return broadcast, 0

    await db.commit()

    event_data = {
        "event": "guard_broadcast_delete",
        "broadcast_id": broadcast.id,
        "requester_telegram_id": requester.telegram_id,
        "deliveries": [
            {
                "chat_id": item.recipient_telegram_id,
                "message_id": item.message_id,
            }
            for item in deliveries
        ],
    }

    try:
        await redis.xadd(VMS_STREAM_NAME, {"payload": json.dumps(event_data)})
    except Exception as exc:
        logger.error("Failed to enqueue broadcast %s deletion to Redis stream: %s", broadcast.id, exc)
        broadcast.delete_requested_at = None
        broadcast.deleted_by = None
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue broadcast deletion",
        ) from exc

    await log_user_activity(
        db,
        requester.id,
        "broadcast_delete_requested",
        {"broadcast_id": broadcast.id, "total_to_delete": len(deliveries)},
    )
    await db.refresh(broadcast)
    return broadcast, len(deliveries)


async def update_broadcast_delete_status(
    *,
    db: AsyncSession,
    broadcast_id: int,
    deleted_count: int,
    delete_failed_count: int,
    deleted_recipient_ids: list[int],
) -> BroadcastMessage:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broadcast not found",
        )

    now = datetime.now(timezone.utc)
    broadcast.deleted_count = deleted_count
    broadcast.delete_failed_count = delete_failed_count
    broadcast.deleted_at = now

    if deleted_recipient_ids:
        await db.execute(
            update(BroadcastDelivery)
            .where(
                BroadcastDelivery.broadcast_id == broadcast_id,
                BroadcastDelivery.recipient_telegram_id.in_(deleted_recipient_ids),
            )
            .values(deleted_at=now)
        )

    await db.commit()
    await db.refresh(broadcast)
    return broadcast
