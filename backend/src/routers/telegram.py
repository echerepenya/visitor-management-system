import datetime
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from starlette import status
from redis.asyncio import Redis

from src.database import get_db, get_redis
from src.models.apartment import Apartment
from src.models.car import Car
from src.models.request import GuestRequest, RequestType, RequestStatus
from src.models.user import User, UserRole
from src.routers.requests import CreateRequestSchema
from src.schemas.broadcast import (
    BroadcastCreateRequest,
    BroadcastCreateResponse,
    BroadcastDeleteRequest,
    BroadcastDeleteResponse,
    BroadcastDeleteStatusUpdateRequest,
    BroadcastDeleteStatusUpdateResponse,
    BroadcastPreviewRequest,
    BroadcastPreviewResponse,
    BroadcastStatusUpdateRequest,
    BroadcastStatusUpdateResponse,
)
from src.schemas.car_complaint import (
    CarComplaintCreateRequest,
    CarComplaintCreateResponse,
    CarComplaintPreviewRequest,
    CarComplaintPreviewResponse,
)
from src.schemas.user import UserResponse
from src.security import get_api_key
from src.services.broadcast import (
    count_broadcast_recipients,
    create_and_enqueue_broadcast,
    get_authorized_broadcast_sender,
    request_broadcast_deletion,
    update_broadcast_delete_status,
    update_broadcast_status,
)
from src.services.car_complaints import (
    create_car_complaint,
    preview_car_complaint,
)
from src.services.car_photo_recognition.orchestrator import (
    enforce_recognition_rate_limit,
    enqueue_car_photo_recognition,
)
from src.services.s3 import S3StorageClient, get_s3_client
from src.services.users import get_user_by_telegram_id, get_resident_contact_guard_users, log_user_activity
from src.services.websocket_manager import manager
from src.utils import normalize_plate, normalize_phone

MAX_CAR_PHOTO_SIZE_BYTES = 20 * 1024 * 1024

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/telegram", tags=["Telegram"], dependencies=[Depends(get_api_key)])


@router.get("/residents", response_model=list[int])
async def get_residents_telegram_ids(db: AsyncSession = Depends(get_db)):
    stmt = select(User.telegram_id).where(User.role == UserRole.RESIDENT, User.telegram_id.isnot(None))
    result = await db.execute(stmt)
    return list(result.scalars().all())


class TelegramLoginSchema(BaseModel):
    phone: str
    telegram_id: int
    first_name: str | None = None


@router.post("/login")
async def telegram_login(data: TelegramLoginSchema, db: AsyncSession = Depends(get_db)):
    clean_phone = normalize_phone(data.phone)

    stmt = (
        select(User)
        .options(
            selectinload(User.apartment)
            .selectinload(Apartment.building)
        )
        .where(User.phone_number == clean_phone)
    )
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Phone not found")

    if not user.telegram_id:
        user.telegram_id = data.telegram_id
        user.first_telegram_login_at = datetime.datetime.now(datetime.UTC)
    elif user.telegram_id != data.telegram_id:
        logger.warning(f"Telegram ID reassignment attempt for user {user.id}")

    if data.first_name and user.full_name is None:
        user.full_name = data.first_name

    if not user.is_agreed_processing_personal_data:
        user.is_agreed_processing_personal_data = True

    await db.commit()

    return {
        "status": "ok",
        "role": user.role,
        "name": user.full_name,
        "apartment": f"{user.apartment.building.address}, {user.apartment.number}" if user.apartment else "N/A",
        "is_admin": user.is_admin,
        "is_superadmin": user.is_superadmin
    }


class TelegramRequestSchema(BaseModel):
    telegram_id: Optional[int] = None


@router.post("/get-me", response_model=UserResponse)
async def get_telegram_user(payload: TelegramRequestSchema, db: AsyncSession = Depends(get_db)):
    if not payload.telegram_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Telegram ID is required"
        )

    user = await get_user_by_telegram_id(payload.telegram_id, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    await log_user_activity(db, user.id, "get_user_info")
    return user


@router.post("/car-search/{plate}")
async def check_car(
        payload: TelegramRequestSchema,
        plate: str = Path(..., min_length=1, max_length=20, pattern=r'^[A-ZА-ЯІЇЄa-zа-яіїє0-9\s\-]+$'),
        exact: bool = Query(False),
        search_mode: str = Query("full"),
        db: AsyncSession = Depends(get_db)
):
    clean_plate = normalize_plate(plate)
    if not clean_plate:
        raise HTTPException(status_code=400, detail='Неправильний формат номера')

    response_data = {
        "plate": clean_plate,
        "found": False,
        "type": None,
        "multiple": False,
        "info": {}
    }

    active_user = await get_user_by_telegram_id(payload.telegram_id, db) if payload.telegram_id else None
    if active_user:
        await log_user_activity(db, active_user.id, "car_search")

    # ==========================================
    # БЛОК 0. Пошук за частковим збігом
    # ==========================================
    if not exact and 3 <= len(clean_plate) <= 5:
        # Шукаємо у мешканців (ilike для нечутливості до регістру, % для часткового збігу)
        stmt_cars_partial = select(Car.plate_number).where(Car.plate_number.ilike(f"%{clean_plate}%")).limit(10)
        res_cars_partial = await db.execute(stmt_cars_partial)
        partial_cars = res_cars_partial.scalars().all()

        # Шукаємо у гостьових заявках
        stmt_reqs_partial = select(GuestRequest.value).where(GuestRequest.value.ilike(f"%{clean_plate}%"))

        # ДОДАНО: Якщо режим в'їзду - беремо тільки нові заявки
        if search_mode == "entry":
            stmt_reqs_partial = stmt_reqs_partial.where(GuestRequest.status == 'new')

        stmt_reqs_partial = stmt_reqs_partial.limit(10)
        res_reqs_partial = await db.execute(stmt_reqs_partial)
        partial_reqs = res_reqs_partial.scalars().all()

        # Об'єднуємо результати і прибираємо дублікати
        all_matches = list(set(partial_cars + partial_reqs))

        if len(all_matches) > 1:
            response_data["found"] = True
            response_data["multiple"] = True
            response_data["cars"] = all_matches[:10]
            return response_data
        elif len(all_matches) == 1:
            clean_plate = all_matches[0]
            response_data["plate"] = clean_plate

    # ==========================================
    # 1. Search among residents - in cars table
    # ==========================================
    stmt_car = (
        select(Car).options(selectinload(Car.owner).selectinload(User.apartment).selectinload(Apartment.building))
        .where(Car.plate_number == clean_plate)
    )
    res_car = await db.execute(stmt_car)
    car = res_car.scalars().first()

    if car:
        response_data["found"] = True
        response_data["type"] = "resident"

        apt = car.owner.apartment
        response_data["info"] = {
            "owner": car.owner.full_name,
            "owner_telegram_id": car.owner.telegram_id,
            "phone": car.owner.phone_number,
            "building": apt.building.address if apt else None,
            "apartment": apt.number if apt else None
        }
        return response_data

    # ==========================================
    # 2. Else do search in guest requests - in requests table
    # ==========================================
    stmt_req = (select(GuestRequest).options(
        selectinload(GuestRequest.user).selectinload(User.apartment).selectinload(Apartment.building))
                .where(GuestRequest.value == clean_plate)
                )

    # ДОДАНО: Фільтрація по статусу для режиму в'їзду
    if search_mode == "entry":
        stmt_req = stmt_req.where(GuestRequest.status == 'new')

    stmt_req = (
        stmt_req.order_by(func.coalesce(GuestRequest.updated_at, GuestRequest.created_at).desc())
        .limit(1)
    )

    res_req = await db.execute(stmt_req)
    request = res_req.scalars().first()

    if request:
        response_data["found"] = True
        response_data["type"] = "guest"
        apt = request.user.apartment
        response_data["info"] = {
            "invited_by": request.user.full_name,
            "invited_at": (request.updated_at or request.created_at).isoformat() if (
                        request.updated_at or request.created_at) else None,
            "phone": request.user.phone_number,
            "building": apt.building.address if apt else None,
            "apartment": apt.number if apt else None,
            "request_type": getattr(request, "type", None),
            "owner_telegram_id": request.user.telegram_id,
            "status": getattr(request, "status", None)
        }
        return response_data

    # 3. Not found
    return response_data


@router.post("/create-request", status_code=status.HTTP_201_CREATED)
async def create_request(req: CreateRequestSchema, db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)):
    stmt = select(User).where(User.telegram_id == req.telegram_id)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found. Please register via /start")

    clean_value = req.value
    if req.type in [RequestType.GUEST_CAR, RequestType.TAXI]:
        clean_value = normalize_plate(req.value)

    new_request = GuestRequest(
        user_id=user.id,
        type=req.type,
        value=clean_value,
        comment=req.comment,
        status=RequestStatus.NEW
    )

    db.add(new_request)
    await db.commit()
    await db.refresh(new_request)

    guards = await get_resident_contact_guard_users(db)
    guard_telegram_ids = [guard.telegram_id for guard in guards if guard.telegram_id]

    if guard_telegram_ids:
        address = f"{user.apartment.building.address}, {user.apartment.number}" if user.apartment else "N/A"

        event_data = {
            "event": "new_guest_request",
            "guard_telegram_ids": guard_telegram_ids,
            "author_name": user.full_name,
            "author_phone": user.phone_number,
            "author_address": address,
            "value": clean_value,
            "type": new_request.type.value,
            "comment": new_request.comment
        }

        await redis.xadd("vms_stream", {"payload": json.dumps(event_data)})

    await manager.broadcast({
        'event': 'requests_updated',
        'request_id': new_request.id,
        'new_status': RequestStatus.NEW.value
    })

    return {"id": new_request.id, "status": "created"}


@router.post("/resident-contact-guards", response_model=list[UserResponse])
async def get_resident_contact_guards(payload: TelegramRequestSchema, db: AsyncSession = Depends(get_db)):
    active_user = await get_user_by_telegram_id(payload.telegram_id, db) if payload.telegram_id else None
    if active_user:
        await log_user_activity(db, active_user.id, "guard_contacts")

    return await get_resident_contact_guard_users(db)


class TelegramPeerMessageSchema(BaseModel):
    sender_telegram_id: int
    receiver_telegram_id: int
    plate: str
    msg_type: str


@router.post("/log-peer-message")
async def log_peer_message(payload: TelegramPeerMessageSchema, db: AsyncSession = Depends(get_db)):
    sender = await db.scalar(select(User).where(User.telegram_id == payload.sender_telegram_id))
    if not sender:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sender user not found")

    receiver = await db.scalar(select(User).where(User.telegram_id == payload.receiver_telegram_id))
    if not receiver:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receiver user not found")

    details = {
        "receiver_id": receiver.id,
        "receiver_name": receiver.full_name or receiver.username or str(payload.receiver_telegram_id),
        "plate": payload.plate,
        "msg_type": payload.msg_type
    }

    await log_user_activity(db, sender.id, "sent_peer_message", details)
    return {"status": "logged"}


from src.schemas.parking import GuestParkingRequestCreate
from src.services.parking import get_parking_status, create_parking_request, get_system_settings
from src.redis import publish_event

@router.get("/parking/status")
async def telegram_parking_status(db: AsyncSession = Depends(get_db)):
    return await get_parking_status(db)

@router.post("/parking/create-request")
async def telegram_create_parking_request(payload: TelegramRequestSchema, plate: str = Query(...), db: AsyncSession = Depends(get_db)):
    user = await get_user_by_telegram_id(payload.telegram_id, db)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        
    clean_plate = normalize_plate(plate)
    req_data = GuestParkingRequestCreate(license_plate=clean_plate)
    try:
        new_req = await create_parking_request(db, req_data, user.id)
        
        settings = await get_system_settings(db)
        
        guard_post_name = "охорони"
        guard_ids = []
        if settings.guest_parking_post_id:
            stmt = select(User).where(User.id == settings.guest_parking_post_id)
            res = await db.execute(stmt)
            post_user = res.scalar_one_or_none()
            if post_user:
                guard_post_name = post_user.full_name or post_user.username or "охорони"
                if post_user.telegram_id:
                    guard_ids.append(post_user.telegram_id)
        else:
            # Fallback to all resident contact guards if not configured
            guards = await get_resident_contact_guard_users(db)
            guard_ids = [g.telegram_id for g in guards if g.telegram_id]
        
        await publish_event("new_parking_request", {
            "request_id": new_req.id,
            "guard_telegram_ids": guard_ids
        })
        return {"status": "ok", "request_id": new_req.id, "guard_post_name": guard_post_name}
    except HTTPException as e:
        raise e


@router.post("/car-photo-recognition", status_code=status.HTTP_202_ACCEPTED)
async def submit_car_photo_recognition(
    telegram_id: int = Form(...),
    chat_id: int = Form(...),
    status_message_id: int = Form(...),
    photo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    s3_client: S3StorageClient = Depends(get_s3_client),
):
    user = await get_user_by_telegram_id(telegram_id, db)
    if not user or user.role != UserRole.RESIDENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Resident access required",
        )

    await enforce_recognition_rate_limit(redis, user.id)

    photo_bytes = await photo.read()
    if not photo_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty photo payload",
        )
    if len(photo_bytes) > MAX_CAR_PHOTO_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Photo is too large",
        )

    task = await enqueue_car_photo_recognition(
        db=db,
        redis=redis,
        s3_client=s3_client,
        user=user,
        chat_id=chat_id,
        status_message_id=status_message_id,
        photo_bytes=photo_bytes,
        content_type=photo.content_type or "image/jpeg",
    )

    await log_user_activity(db, user.id, "car_photo_recognition", {"task_id": task.task_id})
    return {"status": "queued", "task_id": task.task_id}


@router.post("/broadcast/preview", response_model=BroadcastPreviewResponse)
async def preview_guard_broadcast(
    payload: BroadcastPreviewRequest,
    db: AsyncSession = Depends(get_db),
):
    sender = await get_authorized_broadcast_sender(db, payload.telegram_id)
    recipients_count = await count_broadcast_recipients(db)
    return BroadcastPreviewResponse(
        allowed=True,
        recipients_count=recipients_count,
        is_admin=bool(sender.is_admin),
        is_superadmin=bool(sender.is_superadmin),
    )


@router.post("/broadcast", response_model=BroadcastCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_guard_broadcast(
    payload: BroadcastCreateRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    sender = await get_authorized_broadcast_sender(db, payload.telegram_id)
    broadcast = await create_and_enqueue_broadcast(
        db=db,
        redis=redis,
        sender=sender,
        text=payload.text,
    )
    return BroadcastCreateResponse(
        id=broadcast.id,
        status=broadcast.status,
        total_recipients=broadcast.total_recipients,
    )


@router.patch("/broadcast/{broadcast_id}/status", response_model=BroadcastStatusUpdateResponse)
async def update_guard_broadcast_status(
    broadcast_id: int,
    payload: BroadcastStatusUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    broadcast = await update_broadcast_status(
        db=db,
        broadcast_id=broadcast_id,
        status_value=payload.status,
        sent_count=payload.sent_count,
        failed_count=payload.failed_count,
        deliveries=payload.deliveries,
    )
    return BroadcastStatusUpdateResponse(
        id=broadcast.id,
        status=broadcast.status,
        total_recipients=broadcast.total_recipients,
        sent_count=broadcast.sent_count,
        failed_count=broadcast.failed_count,
        completed_at=broadcast.completed_at,
    )


@router.post(
    "/broadcast/{broadcast_id}/delete",
    response_model=BroadcastDeleteResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def delete_guard_broadcast(
    broadcast_id: int,
    payload: BroadcastDeleteRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    requester = await get_authorized_broadcast_sender(db, payload.telegram_id)
    broadcast, total_to_delete = await request_broadcast_deletion(
        db=db,
        redis=redis,
        broadcast_id=broadcast_id,
        requester=requester,
    )
    return BroadcastDeleteResponse(
        id=broadcast.id,
        status="deleting" if total_to_delete > 0 else "deleted",
        total_to_delete=total_to_delete,
    )


@router.patch(
    "/broadcast/{broadcast_id}/delete-status",
    response_model=BroadcastDeleteStatusUpdateResponse,
)
async def update_guard_broadcast_delete_status(
    broadcast_id: int,
    payload: BroadcastDeleteStatusUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    broadcast = await update_broadcast_delete_status(
        db=db,
        broadcast_id=broadcast_id,
        deleted_count=payload.deleted_count,
        delete_failed_count=payload.delete_failed_count,
        deleted_recipient_ids=payload.deleted_recipient_ids,
    )
    return BroadcastDeleteStatusUpdateResponse(
        id=broadcast.id,
        deleted_count=broadcast.deleted_count,
        delete_failed_count=broadcast.delete_failed_count,
        deleted_at=broadcast.deleted_at,
    )


@router.post("/car-complaints/preview", response_model=CarComplaintPreviewResponse)
async def preview_resident_car_complaint(
    payload: CarComplaintPreviewRequest,
    db: AsyncSession = Depends(get_db),
):
    return await preview_car_complaint(
        db,
        telegram_id=payload.telegram_id,
        task_id=payload.task_id,
    )


@router.post("/car-complaints", response_model=CarComplaintCreateResponse)
async def create_resident_car_complaint(
    payload: CarComplaintCreateRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    s3_client: S3StorageClient = Depends(get_s3_client),
):
    result = await create_car_complaint(
        db,
        s3_client,
        telegram_id=payload.telegram_id,
        task_id=payload.task_id,
        redis=redis,
    )
    response.status_code = (
        status.HTTP_201_CREATED
        if result.outcome == "created"
        else status.HTTP_200_OK
    )
    return result
