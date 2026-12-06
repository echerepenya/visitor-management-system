import enum
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.apartment import Apartment
from src.models.car import Car
from src.models.parking import GuestParkingRequest, ParkingStatus
from src.models.request import GuestRequest, RequestStatus
from src.models.user import User
from src.schemas.car_photo_recognition import PlateSchema
from src.services.pass_requests import PASS_REQUEST_EXPIRATION_HOURS
from src.utils import normalize_plate

CYRILLIC_TO_LATIN_SRC = "АВЕІКМНОРСТУХавеікмнорстух"
CYRILLIC_TO_LATIN_DST = "ABEIKMHOPCTYXABEIKMHOPCTYX"

ACTIVE_PARKING_STATUSES = (
    ParkingStatus.new,
    ParkingStatus.keyfob_issued_entry,
    ParkingStatus.parked,
    ParkingStatus.keyfob_issued_exit,
)


class PlateMatchKind(str, enum.Enum):
    RESIDENT = "resident"
    ACTIVE_PASS = "active_pass"
    ACTIVE_PARKING = "active_parking"
    COMPLETED_PASS = "completed_pass"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class PlateLookupResult:
    normalized_plate: str
    match_kind: PlateMatchKind
    valid_until: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    request_type: Optional[str] = None
    parking_status: Optional[str] = None
    car_id: Optional[int] = None
    request_id: Optional[int] = None
    parking_request_id: Optional[int] = None


def extract_normalized_plate_text(plate: PlateSchema) -> str:
    raw = plate.normalized_text or plate.text or plate.raw_text or ""
    return normalize_plate(raw)


def select_best_plate(plates: list[PlateSchema]) -> Optional[PlateSchema]:
    """
    Selects the best plate candidate by highest confidence with priority for
    valid Ukrainian plates (`is_valid_ua_plate == True`).
    """
    candidates = [plate for plate in plates if extract_normalized_plate_text(plate)]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.is_valid_ua_plate, p.confidence))


def _sql_normalized_plate(column):
    cleaned = func.replace(func.replace(func.replace(column, " ", ""), "-", ""), "\n", "")
    translated = func.translate(cleaned, CYRILLIC_TO_LATIN_SRC, CYRILLIC_TO_LATIN_DST)
    return func.upper(translated)


def _plate_matches(column, clean_plate: str):
    return or_(column == clean_plate, _sql_normalized_plate(column) == clean_plate)


def _format_owner_info(
    owner: Optional[User],
    *,
    include_detailed_info: bool,
) -> dict:
    apt = owner.apartment if owner else None
    building_address = apt.building.address if (apt and apt.building) else None

    info: dict = {
        "building": building_address,
        "owner_telegram_id": owner.telegram_id if owner else None,
    }
    if include_detailed_info:
        info["apartment"] = apt.number if apt else None
        info["phone"] = owner.phone_number if owner else None
        info["owner"] = owner.full_name if owner else None
    return info


async def lookup_car_search_card(
    db: AsyncSession,
    raw_plate: str,
    *,
    include_detailed_info: bool,
) -> dict:
    """
    Looks up a recognized plate using the same data contract as `/api/telegram/car-search/{plate}`
    (resident `cars` -> `guest_requests` -> active `guest_parking_requests`).
    Strips sensitive fields (owner name, phone, apartment) when `include_detailed_info` is False.
    """
    clean_plate = normalize_plate(raw_plate)
    response_data: dict = {
        "plate": clean_plate,
        "found": False,
        "type": None,
        "multiple": False,
        "info": {},
    }
    if not clean_plate:
        return response_data

    # 1. Permanent resident cars
    car_stmt = (
        select(Car)
        .join(User, Car.owner_id == User.id)
        .options(
            selectinload(Car.owner)
            .selectinload(User.apartment)
            .selectinload(Apartment.building)
        )
        .where(
            User.is_deleted.is_(False),
            _plate_matches(Car.plate_number, clean_plate),
        )
        .limit(1)
    )
    car = (await db.execute(car_stmt)).scalars().first()
    if car is not None:
        response_data["found"] = True
        response_data["type"] = "resident"
        response_data["info"] = _format_owner_info(
            car.owner,
            include_detailed_info=include_detailed_info,
        )
        return response_data

    # 2. Guest pass requests (active NEW first, then latest historical request like resident car-search)
    req_base_stmt = (
        select(GuestRequest)
        .options(
            selectinload(GuestRequest.user)
            .selectinload(User.apartment)
            .selectinload(Apartment.building)
        )
        .where(_plate_matches(GuestRequest.value, clean_plate))
    )
    active_req = (
        await db.execute(
            req_base_stmt.where(GuestRequest.status == RequestStatus.NEW)
            .order_by(GuestRequest.created_at.desc())
            .limit(1)
        )
    ).scalars().first()

    guest_req = active_req
    if guest_req is None:
        # 3. Check active guest parking before falling back to historical guest requests
        parking_stmt = (
            select(GuestParkingRequest)
            .options(
                selectinload(GuestParkingRequest.user)
                .selectinload(User.apartment)
                .selectinload(Apartment.building)
            )
            .where(
                GuestParkingRequest.status.in_(ACTIVE_PARKING_STATUSES),
                _plate_matches(GuestParkingRequest.license_plate, clean_plate),
            )
            .order_by(GuestParkingRequest.created_at.desc())
            .limit(1)
        )
        active_parking = (await db.execute(parking_stmt)).scalars().first()
        if active_parking is not None:
            owner_info = _format_owner_info(
                active_parking.user,
                include_detailed_info=include_detailed_info,
            )
            invited_dt = active_parking.updated_at or active_parking.created_at
            info = {
                "building": owner_info["building"],
                "owner_telegram_id": owner_info["owner_telegram_id"],
                "invited_at": invited_dt.isoformat() if invited_dt else None,
                "request_type": "guest_parking",
                "status": (
                    active_parking.status.value
                    if hasattr(active_parking.status, "value")
                    else str(active_parking.status)
                ),
            }
            if include_detailed_info:
                info["invited_by"] = owner_info.get("owner")
                info["phone"] = owner_info.get("phone")
                info["apartment"] = owner_info.get("apartment")

            response_data["found"] = True
            response_data["type"] = "guest"
            response_data["info"] = info
            return response_data

        guest_req = (
            await db.execute(
                req_base_stmt.order_by(
                    func.coalesce(GuestRequest.updated_at, GuestRequest.created_at).desc()
                ).limit(1)
            )
        ).scalars().first()

    if guest_req is not None:
        owner_info = _format_owner_info(
            guest_req.user,
            include_detailed_info=include_detailed_info,
        )
        invited_dt = guest_req.updated_at or guest_req.created_at
        info = {
            "building": owner_info["building"],
            "owner_telegram_id": owner_info["owner_telegram_id"],
            "invited_at": invited_dt.isoformat() if invited_dt else None,
            "request_type": (
                guest_req.type.value if hasattr(guest_req.type, "value") else str(guest_req.type)
            ),
            "status": (
                guest_req.status.value
                if hasattr(guest_req.status, "value")
                else str(guest_req.status)
            ),
        }
        if include_detailed_info:
            info["invited_by"] = owner_info.get("owner")
            info["phone"] = owner_info.get("phone")
            info["apartment"] = owner_info.get("apartment")

        response_data["found"] = True
        response_data["type"] = "guest"
        response_data["info"] = info
        return response_data

    return response_data


async def lookup_plate_in_db(db: AsyncSession, raw_plate: str) -> PlateLookupResult:
    clean_plate = normalize_plate(raw_plate)
    if not clean_plate:
        return PlateLookupResult(normalized_plate="", match_kind=PlateMatchKind.NOT_FOUND)

    # 1. Permanent resident cars
    car_stmt = (
        select(Car)
        .join(User, Car.owner_id == User.id)
        .where(
            User.is_deleted.is_(False),
            _plate_matches(Car.plate_number, clean_plate),
        )
        .limit(1)
    )
    car = (await db.execute(car_stmt)).scalars().first()
    if car is not None:
        return PlateLookupResult(
            normalized_plate=clean_plate,
            match_kind=PlateMatchKind.RESIDENT,
            car_id=car.id,
        )

    # 2. Active single-use guest pass (status == NEW)
    active_req_stmt = (
        select(GuestRequest)
        .where(
            GuestRequest.status == RequestStatus.NEW,
            _plate_matches(GuestRequest.value, clean_plate),
        )
        .order_by(GuestRequest.created_at.desc())
        .limit(1)
    )
    active_req = (await db.execute(active_req_stmt)).scalars().first()
    if active_req is not None:
        valid_until = (
            active_req.created_at + timedelta(hours=PASS_REQUEST_EXPIRATION_HOURS)
            if active_req.created_at
            else None
        )
        return PlateLookupResult(
            normalized_plate=clean_plate,
            match_kind=PlateMatchKind.ACTIVE_PASS,
            valid_until=valid_until,
            request_type=active_req.type.value if hasattr(active_req.type, "value") else str(active_req.type),
            request_id=active_req.id,
        )

    # 3. Active guest parking pass
    parking_stmt = (
        select(GuestParkingRequest)
        .where(
            GuestParkingRequest.status.in_(ACTIVE_PARKING_STATUSES),
            _plate_matches(GuestParkingRequest.license_plate, clean_plate),
        )
        .order_by(GuestParkingRequest.created_at.desc())
        .limit(1)
    )
    active_parking = (await db.execute(parking_stmt)).scalars().first()
    if active_parking is not None:
        return PlateLookupResult(
            normalized_plate=clean_plate,
            match_kind=PlateMatchKind.ACTIVE_PARKING,
            parking_status=(
                active_parking.status.value
                if hasattr(active_parking.status, "value")
                else str(active_parking.status)
            ),
            parking_request_id=active_parking.id,
        )

    # 4. Completed guest pass (guard already admitted guest onto territory, matching resident car-search)
    completed_req_stmt = (
        select(GuestRequest)
        .where(
            GuestRequest.status == RequestStatus.COMPLETED,
            _plate_matches(GuestRequest.value, clean_plate),
        )
        .order_by(func.coalesce(GuestRequest.updated_at, GuestRequest.created_at).desc())
        .limit(1)
    )
    completed_req = (await db.execute(completed_req_stmt)).scalars().first()
    if completed_req is not None:
        return PlateLookupResult(
            normalized_plate=clean_plate,
            match_kind=PlateMatchKind.COMPLETED_PASS,
            completed_at=completed_req.updated_at or completed_req.created_at,
            request_type=(
                completed_req.type.value
                if hasattr(completed_req.type, "value")
                else str(completed_req.type)
            ),
            request_id=completed_req.id,
        )

    return PlateLookupResult(
        normalized_plate=clean_plate,
        match_kind=PlateMatchKind.NOT_FOUND,
    )
