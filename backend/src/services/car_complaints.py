import json
import logging
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models.car_complaint import CarComplaint, CarComplaintReport
from src.models.car_photo_recognition import (
    CarPhotoRecognitionStatus,
    CarPhotoRecognitionTask,
)
from src.models.system_settings import SystemSettings
from src.models.user import User, UserRole
from src.schemas.car_complaint import (
    CarComplaintCreateResponse,
    CarComplaintPreviewResponse,
)
from src.services.car_photo_recognition.complaint_eligibility import (
    evaluate_complaint_photo_eligibility,
)
from src.services.car_photo_recognition.plate_matcher import lookup_car_search_card
from src.services.s3 import S3StorageClient, build_car_complaint_s3_key
from src.services.users import get_user_by_telegram_id, log_user_activity
from src.utils import normalize_plate

logger = logging.getLogger(__name__)

VMS_BOT_STREAM = "vms_stream"
NEW_CAR_COMPLAINT_EVENT = "new_car_complaint"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _get_authorized_resident(db: AsyncSession, telegram_id: int) -> User:
    user = await get_user_by_telegram_id(telegram_id, db)
    if not user or user.is_deleted or user.role != UserRole.RESIDENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Повідомити охорону можуть лише авторизовані мешканці.",
        )
    return user


async def _is_task_already_used(db: AsyncSession, task_db_id: int) -> bool:
    complaint_id = await db.scalar(
        select(CarComplaint.id).where(CarComplaint.recognition_task_id == task_db_id).limit(1)
    )
    if complaint_id is not None:
        return True
    report_id = await db.scalar(
        select(CarComplaintReport.id)
        .where(CarComplaintReport.recognition_task_id == task_db_id)
        .limit(1)
    )
    return report_id is not None


async def _validate_task_for_complaint(
    db: AsyncSession,
    *,
    user: User,
    task_id: str,
    now: datetime,
) -> tuple[CarPhotoRecognitionTask, str]:
    task = (
        await db.execute(
            select(CarPhotoRecognitionTask).where(CarPhotoRecognitionTask.task_id == task_id)
        )
    ).scalars().first()

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Фото для повідомлення не знайдено.",
        )

    if task.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостатньо прав для інформування за цим фото.",
        )

    if task.status != CarPhotoRecognitionStatus.COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Розпізнавання цього фото не завершено успішно.",
        )

    max_age = timedelta(minutes=settings.CAR_COMPLAINT_TASK_MAX_AGE_MINUTES)
    if task.created_at is None or (now - _ensure_utc(task.created_at)) > max_age:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Термін дії фото вичерпано. Зробіть нове фото авто.",
        )

    clean_plate = normalize_plate(task.recognized_plate or "")
    if (
        not clean_plate
        or task.plate_confidence is None
        or task.plate_confidence < settings.CAR_RECOGNITION_MIN_CONFIDENCE
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Номер авто на цьому фото не розпізнано з достатньою точністю.",
        )

    if await _is_task_already_used(db, task.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="За цим фото звернення вже оформлено.",
        )

    eligibility = evaluate_complaint_photo_eligibility(task.result_payload)
    if not eligibility.is_eligible:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=eligibility.hint_text or "Фото не відповідає вимогам для інформування охорони.",
        )

    car_search_result = await lookup_car_search_card(
        db,
        clean_plate,
        include_detailed_info=False,
    )
    if car_search_result.get("found"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Авто вже знайдено в базі мешканців або заявках.",
        )

    return task, clean_plate


async def _enforce_user_complaint_rate_limits(
    db: AsyncSession,
    *,
    user_id: int,
    now: datetime,
) -> None:
    max_per_hour = settings.CAR_COMPLAINT_RATE_LIMIT_MAX_PER_HOUR
    max_per_day = settings.CAR_COMPLAINT_RATE_LIMIT_MAX_PER_DAY

    hour_cutoff = now - timedelta(hours=1)
    hour_timestamps = list(
        (
            await db.execute(
                select(CarComplaint.created_at)
                .where(
                    CarComplaint.reporter_id == user_id,
                    CarComplaint.created_at >= hour_cutoff,
                )
                .order_by(CarComplaint.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    if len(hour_timestamps) >= max_per_hour:
        oldest = _ensure_utc(hour_timestamps[0])
        retry_after = max(1, int((oldest + timedelta(hours=1) - now).total_seconds()))
        logger.warning(
            "Hourly car complaint rate limit exceeded for user_id=%s (%d/%d)",
            user_id,
            len(hour_timestamps),
            max_per_hour,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Перевищено ліміт повідомлень ({max_per_hour} на годину). Спробуйте пізніше.",
            headers={"Retry-After": str(retry_after)},
        )

    day_cutoff = now - timedelta(hours=24)
    day_timestamps = list(
        (
            await db.execute(
                select(CarComplaint.created_at)
                .where(
                    CarComplaint.reporter_id == user_id,
                    CarComplaint.created_at >= day_cutoff,
                )
                .order_by(CarComplaint.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    if len(day_timestamps) >= max_per_day:
        oldest = _ensure_utc(day_timestamps[0])
        retry_after = max(1, int((oldest + timedelta(hours=24) - now).total_seconds()))
        logger.warning(
            "Daily car complaint rate limit exceeded for user_id=%s (%d/%d)",
            user_id,
            len(day_timestamps),
            max_per_day,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Перевищено добовий ліміт повідомлень ({max_per_day} на добу). Спробуйте пізніше.",
            headers={"Retry-After": str(retry_after)},
        )


async def _find_active_plate_complaint(
    db: AsyncSession,
    *,
    plate_number: str,
    now: datetime,
) -> CarComplaint | None:
    cooldown_cutoff = now - timedelta(minutes=settings.CAR_COMPLAINT_PLATE_COOLDOWN_MINUTES)
    return (
        await db.execute(
            select(CarComplaint)
            .where(
                CarComplaint.plate_number == plate_number,
                CarComplaint.created_at >= cooldown_cutoff,
            )
            .order_by(CarComplaint.created_at.desc())
            .limit(1)
        )
    ).scalars().first()


async def _has_user_reported_complaint(
    db: AsyncSession,
    *,
    complaint: CarComplaint,
    user_id: int,
) -> bool:
    if complaint.reporter_id == user_id:
        return True
    existing_report_id = await db.scalar(
        select(CarComplaintReport.id)
        .where(
            CarComplaintReport.complaint_id == complaint.id,
            CarComplaintReport.user_id == user_id,
        )
        .limit(1)
    )
    return existing_report_id is not None


async def preview_car_complaint(
    db: AsyncSession,
    *,
    telegram_id: int,
    task_id: str,
) -> CarComplaintPreviewResponse:
    now = datetime.now(timezone.utc)
    user = await _get_authorized_resident(db, telegram_id)
    _, clean_plate = await _validate_task_for_complaint(
        db,
        user=user,
        task_id=task_id,
        now=now,
    )

    active_complaint = await _find_active_plate_complaint(
        db,
        plate_number=clean_plate,
        now=now,
    )
    if active_complaint is not None:
        already_by_me = await _has_user_reported_complaint(
            db,
            complaint=active_complaint,
            user_id=user.id,
        )
        if not already_by_me:
            await _enforce_user_complaint_rate_limits(db, user_id=user.id, now=now)
        return CarComplaintPreviewResponse(
            allowed=True,
            plate_number=clean_plate,
            already_reported=True,
            already_reported_by_me=already_by_me,
            existing_complaint_id=active_complaint.id,
            reported_at=active_complaint.created_at,
            reports_count=active_complaint.reports_count,
        )

    await _enforce_user_complaint_rate_limits(db, user_id=user.id, now=now)
    return CarComplaintPreviewResponse(
        allowed=True,
        plate_number=clean_plate,
        already_reported=False,
        already_reported_by_me=False,
    )


async def get_complaint_recipient_telegram_ids(db: AsyncSession) -> list[int]:
    settings_row = (
        await db.execute(select(SystemSettings).where(SystemSettings.id == 1))
    ).scalars().first()
    if settings_row is None or not settings_row.complaint_recipient_ids:
        return []

    configured_ids = [
        int(uid)
        for uid in settings_row.complaint_recipient_ids
        if isinstance(uid, int) or (isinstance(uid, str) and uid.isdigit())
    ]
    if not configured_ids:
        return []

    stmt = select(User.telegram_id).where(
        User.id.in_(configured_ids),
        User.is_deleted.is_(False),
        User.telegram_id.is_not(None),
        or_(
            User.role == UserRole.GUARD,
            User.is_admin.is_(True),
            User.is_superadmin.is_(True),
        ),
    )
    rows = (await db.execute(stmt)).scalars().all()
    seen: set[int] = set()
    telegram_ids: list[int] = []
    for tg_id in rows:
        if tg_id is not None and tg_id not in seen:
            seen.add(tg_id)
            telegram_ids.append(int(tg_id))
    return telegram_ids


def _format_reporter_address(user) -> str | None:
    building = getattr(user, "building", None)
    apartment_number = getattr(user, "apartment_number", None)
    if building and apartment_number:
        return f"{building}, кв. {apartment_number}"
    if building:
        return str(building)
    if apartment_number:
        return f"кв. {apartment_number}"
    return None


async def _publish_new_complaint_notification(
    *,
    db: AsyncSession,
    redis: Redis | None,
    s3_client: S3StorageClient,
    complaint: CarComplaint,
    reporter,
) -> None:
    if redis is None:
        return

    recipient_telegram_ids = await get_complaint_recipient_telegram_ids(db)
    if not recipient_telegram_ids:
        return

    photo_url: str | None = None
    try:
        photo_url = s3_client.generate_presigned_url(
            complaint.s3_key,
            expires_in=settings.CAR_COMPLAINT_PRESIGNED_URL_EXPIRES_SECONDS,
            bucket=complaint.s3_bucket or None,
        )
    except Exception as exc:
        logger.warning(
            "Failed to generate presigned URL for complaint #%s notification: %s",
            complaint.id,
            exc,
        )

    event_payload = {
        "event": NEW_CAR_COMPLAINT_EVENT,
        "complaint_id": complaint.id,
        "plate_number": complaint.plate_number,
        "reported_at": complaint.created_at.isoformat() if complaint.created_at else None,
        "photo_url": photo_url,
        "reporter_name": getattr(reporter, "full_name", None),
        "reporter_phone": getattr(reporter, "phone_number", None),
        "reporter_address": _format_reporter_address(reporter),
        "recipient_telegram_ids": recipient_telegram_ids,
    }
    try:
        await redis.xadd(VMS_BOT_STREAM, {"payload": json.dumps(event_payload)})
    except Exception as exc:
        logger.error(
            "Failed to publish %s event for complaint #%s to %s: %s",
            NEW_CAR_COMPLAINT_EVENT,
            complaint.id,
            VMS_BOT_STREAM,
            exc,
        )


async def create_car_complaint(
    db: AsyncSession,
    s3_client: S3StorageClient,
    *,
    telegram_id: int,
    task_id: str,
    redis: Redis | None = None,
) -> CarComplaintCreateResponse:
    now = datetime.now(timezone.utc)
    user = await _get_authorized_resident(db, telegram_id)
    task, clean_plate = await _validate_task_for_complaint(
        db,
        user=user,
        task_id=task_id,
        now=now,
    )

    # Serialize concurrent complaint submissions for the same plate across workers
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtext(f"car_complaint:{clean_plate}")))
    )

    # Re-check task uniqueness after acquiring lock
    if await _is_task_already_used(db, task.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="За цим фото звернення вже оформлено.",
        )

    active_complaint = await _find_active_plate_complaint(
        db,
        plate_number=clean_plate,
        now=now,
    )
    if active_complaint is not None:
        already_by_me = await _has_user_reported_complaint(
            db,
            complaint=active_complaint,
            user_id=user.id,
        )
        if already_by_me:
            return CarComplaintCreateResponse(
                outcome="already_reported",
                complaint_id=active_complaint.id,
                plate_number=active_complaint.plate_number,
                reported_at=active_complaint.created_at,
                reports_count=active_complaint.reports_count,
                supporter_added=False,
                s3_key=None,
            )

        await _enforce_user_complaint_rate_limits(db, user_id=user.id, now=now)

        report = CarComplaintReport(
            complaint_id=active_complaint.id,
            user_id=user.id,
            recognition_task_id=task.id,
        )
        db.add(report)
        active_complaint.reports_count += 1
        active_complaint.last_reported_at = now
        await db.commit()
        await db.refresh(active_complaint)

        await log_user_activity(
            db,
            user.id,
            "car_complaint_confirmed",
            {
                "complaint_id": active_complaint.id,
                "plate": clean_plate,
                "reports_count": active_complaint.reports_count,
            },
        )
        logger.info(
            "Added supporter confirmation from user_id=%s to car complaint #%s (plate=%s, reports_count=%d)",
            user.id,
            active_complaint.id,
            clean_plate,
            active_complaint.reports_count,
        )
        return CarComplaintCreateResponse(
            outcome="already_reported",
            complaint_id=active_complaint.id,
            plate_number=active_complaint.plate_number,
            reported_at=active_complaint.created_at,
            reports_count=active_complaint.reports_count,
            supporter_added=True,
            s3_key=None,
        )

    await _enforce_user_complaint_rate_limits(db, user_id=user.id, now=now)

    complaint = CarComplaint(
        recognition_task_id=task.id,
        reporter_id=user.id,
        plate_number=clean_plate,
        phash=task.phash,
        s3_bucket=s3_client.bucket,
        s3_key="",
        reports_count=1,
        last_reported_at=now,
    )
    db.add(complaint)
    await db.flush()

    dest_key = build_car_complaint_s3_key(complaint.id, now=now)
    complaint.s3_key = dest_key
    source_bucket = task.s3_bucket
    source_key = task.s3_key
    source_task_id = task.task_id

    try:
        await s3_client.copy_object(
            source_key,
            dest_key,
            source_bucket=source_bucket,
        )
    except ClientError as exc:
        await db.rollback()
        error_code = str(exc.response.get("Error", {}).get("Code", ""))
        logger.error(
            "Failed to copy complaint photo s3://%s/%s -> %s: %s",
            source_bucket,
            source_key,
            dest_key,
            exc,
        )
        if error_code in {"NoSuchKey", "404", "NotFound"}:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Фото для повідомлення вже недоступне. Зробіть нове фото авто.",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не вдалося зберегти фото повідомлення. Спробуйте пізніше.",
        )
    except Exception as exc:
        await db.rollback()
        logger.error(
            "Unexpected S3 error copying complaint photo for task %s: %s",
            source_task_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не вдалося зберегти фото повідомлення. Спробуйте пізніше.",
        )

    await db.commit()
    await db.refresh(complaint)

    await log_user_activity(
        db,
        user.id,
        "car_complaint_created",
        {
            "complaint_id": complaint.id,
            "plate": clean_plate,
            "s3_key": complaint.s3_key,
        },
    )
    await _publish_new_complaint_notification(
        db=db,
        redis=redis,
        s3_client=s3_client,
        complaint=complaint,
        reporter=user,
    )
    logger.info(
        "Created car complaint #%s for plate=%s by user_id=%s (s3://%s/%s)",
        complaint.id,
        clean_plate,
        user.id,
        complaint.s3_bucket,
        complaint.s3_key,
    )
    return CarComplaintCreateResponse(
        outcome="created",
        complaint_id=complaint.id,
        plate_number=complaint.plate_number,
        reported_at=complaint.created_at,
        reports_count=complaint.reports_count,
        supporter_added=False,
        s3_key=complaint.s3_key,
    )
