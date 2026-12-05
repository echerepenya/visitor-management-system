from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.car_photo_recognition import (
    CarPhotoRecognitionStatus,
    CarPhotoRecognitionTask,
)
from src.schemas.car_photo_recognition import CarPhotoRecognitionCallbackPayload


async def create_recognition_task(
    db: AsyncSession,
    *,
    task_id: str,
    user_id: int,
    chat_id: int,
    status_message_id: int,
    s3_bucket: str,
    s3_key: str,
) -> CarPhotoRecognitionTask:
    task = CarPhotoRecognitionTask(
        task_id=task_id,
        user_id=user_id,
        chat_id=chat_id,
        status_message_id=status_message_id,
        s3_bucket=s3_bucket,
        s3_key=s3_key,
        status=CarPhotoRecognitionStatus.PENDING,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


async def mark_recognition_task_failed(db: AsyncSession, task_id: str, error: str) -> None:
    now = datetime.now(timezone.utc)
    stmt = (
        update(CarPhotoRecognitionTask)
        .where(
            CarPhotoRecognitionTask.task_id == task_id,
            CarPhotoRecognitionTask.status == CarPhotoRecognitionStatus.PENDING,
        )
        .values(
            status=CarPhotoRecognitionStatus.FAILED,
            error=error,
            completed_at=now,
            updated_at=now,
        )
    )
    await db.execute(stmt)
    await db.commit()


async def claim_pending_task_for_callback(
    db: AsyncSession,
    *,
    payload: CarPhotoRecognitionCallbackPayload,
    recognized_plate: str | None,
    plate_confidence: float | None,
) -> tuple[CarPhotoRecognitionTask | None, bool]:
    """
    Atomically transitions a PENDING CarPhotoRecognitionTask to COMPLETED/FAILED.

    Returns:
      - (task, True)  if this call claimed and transitioned the pending task;
      - (task, False) if the task already exists in a terminal status (duplicate callback);
      - (None, False) if task_id does not exist.
    """
    now = datetime.now(timezone.utc)
    target_status = (
        CarPhotoRecognitionStatus.COMPLETED
        if payload.status == "completed"
        else CarPhotoRecognitionStatus.FAILED
    )

    stmt = (
        update(CarPhotoRecognitionTask)
        .where(
            CarPhotoRecognitionTask.task_id == payload.task_id,
            CarPhotoRecognitionTask.status == CarPhotoRecognitionStatus.PENDING,
        )
        .values(
            status=target_status,
            phash=payload.phash,
            has_vehicle=payload.has_vehicle,
            has_plate=payload.has_plate,
            recognized_plate=recognized_plate,
            plate_confidence=plate_confidence,
            processing_time_ms=payload.processing_time_ms,
            result_payload=payload.model_dump(mode="json"),
            error=payload.error,
            completed_at=now,
            updated_at=now,
        )
        .returning(CarPhotoRecognitionTask)
    )

    result = await db.execute(stmt)
    claimed_task = result.scalars().first()
    if claimed_task is not None:
        await db.commit()
        return claimed_task, True

    existing_res = await db.execute(
        select(CarPhotoRecognitionTask).where(CarPhotoRecognitionTask.task_id == payload.task_id)
    )
    existing_task = existing_res.scalars().first()
    return existing_task, False


async def expire_timed_out_tasks(
    db: AsyncSession,
    timeout_seconds: int,
    now: datetime | None = None,
) -> list[CarPhotoRecognitionTask]:
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - timedelta(seconds=timeout_seconds)

    stmt = (
        update(CarPhotoRecognitionTask)
        .where(
            CarPhotoRecognitionTask.status == CarPhotoRecognitionStatus.PENDING,
            CarPhotoRecognitionTask.created_at <= cutoff,
        )
        .values(
            status=CarPhotoRecognitionStatus.TIMED_OUT,
            error="Car photo recognition worker timeout",
            completed_at=current_time,
            updated_at=current_time,
        )
        .returning(CarPhotoRecognitionTask)
    )

    result = await db.execute(stmt)
    expired_tasks = list(result.scalars().all())
    if expired_tasks:
        await db.commit()
    return expired_tasks
