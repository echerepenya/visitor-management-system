import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.database import AsyncSessionLocal, get_redis
from src.models.car_photo_recognition import CarPhotoRecognitionTask
from src.models.user import User
from src.schemas.car_photo_recognition import CarPhotoRecognitionCallbackPayload
from src.services.car_photo_recognition.formatter import (
    format_recognition_result_message,
    format_recognition_timeout_message,
)
from src.services.car_photo_recognition.plate_matcher import (
    extract_normalized_plate_text,
    lookup_plate_in_db,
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


async def _publish_recognition_result_to_bot(
    redis: Redis,
    *,
    task_id: str,
    chat_id: int,
    status_message_id: int,
    text: str,
) -> None:
    event_data = {
        "event": BOT_RESULT_EVENT,
        "task_id": task_id,
        "chat_id": chat_id,
        "status_message_id": status_message_id,
        "text": text,
    }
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

    min_confidence = settings.CAR_RECOGNITION_MIN_CONFIDENCE
    lookup_result = None
    if (
        payload.status == "completed"
        and payload.has_vehicle
        and best_plate is not None
        and best_plate_text
        and best_plate.confidence >= min_confidence
    ):
        lookup_result = await lookup_plate_in_db(db, best_plate_text)

    message_text = format_recognition_result_message(
        payload,
        best_plate=best_plate,
        lookup_result=lookup_result,
        min_confidence=min_confidence,
        include_diagnostics=True,
    )

    await _publish_recognition_result_to_bot(
        redis,
        task_id=task.task_id,
        chat_id=task.chat_id,
        status_message_id=task.status_message_id,
        text=message_text,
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
                await _publish_recognition_result_to_bot(
                    redis,
                    task_id=task.task_id,
                    chat_id=task.chat_id,
                    status_message_id=task.status_message_id,
                    text=timeout_text,
                )
            except Exception as exc:
                logger.error("Failed to notify timeout for car photo recognition task %s: %s", task.task_id, exc)

        if expired_tasks:
            logger.info("Timed out %d pending car photo recognition tasks", len(expired_tasks))
        return expired_tasks
