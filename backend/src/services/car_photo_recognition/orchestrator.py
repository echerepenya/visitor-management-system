import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.database import AsyncSessionLocal, get_redis
from src.models.car_photo_recognition import CarPhotoRecognitionTask
from src.models.user import User, UserRole
from src.schemas.car_photo_recognition import CarPhotoRecognitionCallbackPayload
from src.services.car_photo_recognition.complaint_eligibility import (
    evaluate_complaint_photo_eligibility,
)
from src.services.car_photo_recognition.formatter import (
    format_recognition_fallback_message,
    format_recognition_timeout_message,
)
from src.services.car_photo_recognition.plate_matcher import (
    extract_normalized_plate_text,
    lookup_car_search_card,
    select_best_plate,
)
from src.services.car_photo_recognition.task_store import (
    claim_pending_task_for_callback,
    create_recognition_task,
    expire_timed_out_tasks,
    mark_recognition_task_failed,
)
from src.services.s3 import S3StorageClient, build_car_photo_s3_key

logger = logging.getLogger(__name__)

VMS_BOT_STREAM = "vms_stream"
BOT_RESULT_EVENT = "car_photo_recognition_result"
RATE_LIMIT_KEY_PREFIX = "car_photo_recognition:rate_limit"


async def enforce_recognition_rate_limit(redis: Redis, user_id: int) -> None:
    max_requests = settings.CAR_RECOGNITION_RATE_LIMIT_MAX_REQUESTS
    window_seconds = settings.CAR_RECOGNITION_RATE_LIMIT_WINDOW_SECONDS
    rate_key = f"{RATE_LIMIT_KEY_PREFIX}:{user_id}"

    current_count = await redis.incr(rate_key)
    if current_count == 1:
        await redis.expire(rate_key, window_seconds)

    if current_count > max_requests:
        ttl = await redis.ttl(rate_key)
        if ttl == -1:
            await redis.expire(rate_key, window_seconds)
            ttl = window_seconds
        headers = {"Retry-After": str(max(int(ttl), 1))} if ttl and ttl > 0 else None
        logger.warning(
            "Car photo recognition rate limit exceeded for user_id=%s (%d/%d in %ds)",
            user_id,
            current_count,
            max_requests,
            window_seconds,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded ({max_requests} photos per {window_seconds}s)",
            headers=headers,
        )


def _is_detailed_info_allowed(user: User | None) -> bool:
    if user is None:
        return False
    return bool(user.role == UserRole.GUARD or user.is_admin or user.is_superadmin)


def _serialize_requester(user: User | None, fallback_chat_id: int) -> dict:
    if user is None:
        return {
            "telegram_id": fallback_chat_id,
            "role": UserRole.RESIDENT.value,
            "is_admin": False,
            "is_superadmin": False,
        }
    return {
        "telegram_id": user.telegram_id or fallback_chat_id,
        "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        "is_admin": bool(user.is_admin),
        "is_superadmin": bool(user.is_superadmin),
    }


async def _publish_recognition_event_to_bot(
    redis: Redis,
    *,
    task_id: str,
    chat_id: int,
    status_message_id: int,
    outcome: str,
    text: str | None = None,
    car_search_result: dict | None = None,
    requester: dict | None = None,
    plate: str | None = None,
    confidence: float | None = None,
    processing_time_ms: int | None = None,
    complaint_eligible: bool | None = None,
    complaint_hint: str | None = None,
) -> None:
    event_data: dict = {
        "event": BOT_RESULT_EVENT,
        "task_id": task_id,
        "chat_id": chat_id,
        "status_message_id": status_message_id,
        "outcome": outcome,
    }
    if text is not None:
        event_data["text"] = text
    if car_search_result is not None:
        event_data["car_search_result"] = car_search_result
    if requester is not None:
        event_data["requester"] = requester
    if plate is not None:
        event_data["plate"] = plate
    if confidence is not None:
        event_data["confidence"] = confidence
    if processing_time_ms is not None:
        event_data["processing_time_ms"] = processing_time_ms
    if complaint_eligible is not None:
        event_data["complaint_eligible"] = complaint_eligible
    if complaint_hint is not None:
        event_data["complaint_hint"] = complaint_hint

    await redis.xadd(VMS_BOT_STREAM, {"payload": json.dumps(event_data)})


async def enqueue_car_photo_recognition(
    *,
    db: AsyncSession,
    redis: Redis,
    s3_client: S3StorageClient,
    user: User,
    chat_id: int,
    status_message_id: int,
    photo_bytes: bytes,
    content_type: str = "image/jpeg",
) -> CarPhotoRecognitionTask:
    task_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    s3_key = build_car_photo_s3_key(task_id, now=now)

    # Upload to S3 before enqueuing task to the worker Redis stream
    await s3_client.upload_bytes(s3_key, photo_bytes, content_type=content_type)

    task = await create_recognition_task(
        db,
        task_id=task_id,
        user_id=user.id,
        chat_id=chat_id,
        status_message_id=status_message_id,
        s3_bucket=s3_client.bucket,
        s3_key=s3_key,
    )

    stream_payload = {
        "task_id": task_id,
        "s3_bucket": s3_client.bucket,
        "s3_key": s3_key,
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    try:
        await redis.xadd(
            settings.CAR_RECOGNITION_REDIS_STREAM,
            {"payload": json.dumps(stream_payload)},
        )
    except Exception as exc:
        logger.error("Failed to enqueue car photo recognition task %s to Redis stream: %s", task_id, exc)
        await mark_recognition_task_failed(db, task_id, f"Failed to publish task to Redis stream: {exc}")
        raise

    logger.info(
        "Enqueued car photo recognition task %s (s3://%s/%s) for user %s",
        task_id,
        s3_client.bucket,
        s3_key,
        user.id,
    )
    return task


async def process_recognition_callback(
    *,
    db: AsyncSession,
    redis: Redis,
    payload: CarPhotoRecognitionCallbackPayload,
) -> dict:
    best_plate = (
        select_best_plate(payload.plates)
        if payload.status == "completed" and payload.has_vehicle
        else None
    )
    best_plate_text = extract_normalized_plate_text(best_plate) if best_plate else None
    best_plate_confidence = best_plate.confidence if best_plate else None

    task, claimed = await claim_pending_task_for_callback(
        db,
        payload=payload,
        recognized_plate=best_plate_text,
        plate_confidence=best_plate_confidence,
    )

    if task is None:
        logger.warning("Received car photo recognition callback for unknown task_id=%s", payload.task_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Car photo recognition task not found",
        )

    if not claimed:
        logger.info(
            "Ignoring duplicate car photo recognition callback for task_id=%s (status=%s)",
            payload.task_id,
            task.status,
        )
        return {"status": "duplicate", "task_id": payload.task_id}

    requester_user = (
        await db.execute(select(User).where(User.id == task.user_id))
    ).scalars().first()
    detailed_allowed = _is_detailed_info_allowed(requester_user)
    is_admin_requester = bool(
        requester_user and (requester_user.is_admin or requester_user.is_superadmin)
    )

    min_confidence = settings.CAR_RECOGNITION_MIN_CONFIDENCE
    is_plate_confidently_recognized = bool(
        payload.status == "completed"
        and payload.has_vehicle
        and best_plate is not None
        and best_plate_text
        and best_plate.confidence >= min_confidence
    )

    if is_plate_confidently_recognized and best_plate_text is not None:
        car_search_result = await lookup_car_search_card(
            db,
            best_plate_text,
            include_detailed_info=detailed_allowed,
        )
        complaint_eligible: bool | None = None
        complaint_hint: str | None = None
        if (
            not car_search_result.get("found")
            and requester_user is not None
            and requester_user.role == UserRole.RESIDENT
        ):
            eligibility = evaluate_complaint_photo_eligibility(payload, plate=best_plate)
            complaint_eligible = eligibility.is_eligible
            complaint_hint = eligibility.hint_text

        await _publish_recognition_event_to_bot(
            redis,
            task_id=task.task_id,
            chat_id=task.chat_id,
            status_message_id=task.status_message_id,
            outcome="recognized",
            car_search_result=car_search_result,
            requester=_serialize_requester(requester_user, task.chat_id),
            plate=best_plate_text,
            confidence=best_plate_confidence,
            processing_time_ms=payload.processing_time_ms,
            complaint_eligible=complaint_eligible,
            complaint_hint=complaint_hint,
        )
    else:
        fallback_text = format_recognition_fallback_message(
            payload,
            best_plate=best_plate,
            min_confidence=min_confidence,
            include_diagnostics=is_admin_requester,
        )
        await _publish_recognition_event_to_bot(
            redis,
            task_id=task.task_id,
            chat_id=task.chat_id,
            status_message_id=task.status_message_id,
            outcome="fallback",
            text=fallback_text,
            processing_time_ms=payload.processing_time_ms,
        )

    logger.info(
        "Processed car photo recognition callback for task_id=%s (status=%s, plate=%s, confidence=%s)",
        task.task_id,
        payload.status,
        best_plate_text,
        best_plate_confidence,
    )
    return {"status": "ok", "task_id": task.task_id}


async def check_timed_out_recognition_tasks() -> list[CarPhotoRecognitionTask]:
    redis = await get_redis()
    async with AsyncSessionLocal() as session:
        expired_tasks = await expire_timed_out_tasks(
            session,
            timeout_seconds=settings.CAR_RECOGNITION_TASK_TIMEOUT_SECONDS,
        )
        timeout_text = format_recognition_timeout_message()
        for task in expired_tasks:
            try:
                await _publish_recognition_event_to_bot(
                    redis,
                    task_id=task.task_id,
                    chat_id=task.chat_id,
                    status_message_id=task.status_message_id,
                    outcome="fallback",
                    text=timeout_text,
                )
            except Exception as exc:
                logger.error("Failed to notify timeout for car photo recognition task %s: %s", task.task_id, exc)

        if expired_tasks:
            logger.info("Timed out %d pending car photo recognition tasks", len(expired_tasks))
        return expired_tasks
