import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from src.config import settings
from src.database import get_db, get_redis
from src.main import app
from src.models.apartment import Apartment
from src.models.building import Building
from src.models.car import Car
from src.models.car_photo_recognition import (
    CarPhotoRecognitionStatus,
    CarPhotoRecognitionTask,
)
from src.models.parking import GuestParkingRequest, ParkingStatus
from src.models.request import GuestRequest, RequestStatus, RequestType
from src.models.user import User, UserRole
from src.schemas.car_photo_recognition import (
    BBoxSchema,
    CarPhotoRecognitionCallbackPayload,
    DetectionSchema,
    ImageQualitySchema,
    PlateSchema,
)
from src.services.car_photo_recognition.complaint_eligibility import (
    ComplaintPhotoRejectionReason,
    evaluate_complaint_photo_eligibility,
)
from src.services.car_photo_recognition.formatter import (
    format_recognition_fallback_message,
    format_recognition_timeout_message,
)
from src.services.car_photo_recognition.plate_matcher import (
    PlateMatchKind,
    lookup_car_search_card,
    lookup_plate_in_db,
    select_best_plate,
)
from src.services.car_photo_recognition.task_store import expire_timed_out_tasks
from src.services.s3 import _build_botocore_config, get_s3_client


class FakeRedis:
    def __init__(self) -> None:
        self.streams: list[tuple[str, dict]] = []
        self._counters: dict[str, int] = {}
        self._ttls: dict[str, int] = {}

    async def xadd(self, stream_name: str, fields: dict) -> str:
        self.streams.append((stream_name, fields))
        return f"{len(self.streams)}-0"

    async def incr(self, key: str) -> int:
        self._counters[key] = self._counters.get(key, 0) + 1
        return self._counters[key]

    async def expire(self, key: str, seconds: int) -> bool:
        self._ttls[key] = seconds
        return True

    async def ttl(self, key: str) -> int:
        if key not in self._counters:
            return -2
        return self._ttls.get(key, -1)

    def events_for(self, stream_name: str) -> list[dict]:
        return [
            json.loads(fields["payload"])
            for name, fields in self.streams
            if name == stream_name
        ]


class FakeS3Client:
    def __init__(self, bucket: str = "test-vms-bucket") -> None:
        self.bucket = bucket
        self.uploads: list[tuple[str, bytes, str]] = []

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "image/jpeg",
    ) -> str:
        self.uploads.append((key, data, content_type))
        return key


async def _create_user(
    session,
    *,
    phone_number: str,
    telegram_id: int,
    full_name: str | None = None,
    apartment: Apartment | None = None,
    role: UserRole = UserRole.RESIDENT,
    is_admin: bool = False,
    is_superadmin: bool = False,
    is_deleted: bool = False,
) -> User:
    user = User(
        phone_number=phone_number,
        role=role,
        full_name=full_name or f"User {phone_number}",
        apartment=apartment,
        is_admin=is_admin,
        is_superadmin=is_superadmin,
        is_deleted=is_deleted,
    )
    session.add(user)
    await session.flush()
    # User.before_insert resets telegram_id to None; set it after initial insert.
    user.telegram_id = telegram_id
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
def recognition_test_deps(db_session, monkeypatch):
    fake_redis = FakeRedis()
    fake_s3 = FakeS3Client()

    monkeypatch.setenv("API_KEY", "test-bot-api-key")
    monkeypatch.setattr(settings, "CAR_RECOGNITION_CALLBACK_TOKEN", "super-secret-ml-token")
    monkeypatch.setattr(settings, "CAR_RECOGNITION_REDIS_STREAM", "car_photo_recognition:tasks")
    monkeypatch.setattr(settings, "CAR_RECOGNITION_MIN_CONFIDENCE", 0.75)

    async def override_get_db():
        yield db_session

    async def override_get_redis():
        return fake_redis

    def override_get_s3():
        return fake_s3

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    app.dependency_overrides[get_s3_client] = override_get_s3

    try:
        yield {"redis": fake_redis, "s3": fake_s3}
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
async def api_client(recognition_test_deps):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def _sample_callback_payload(task_id: str, **overrides) -> dict:
    base = {
        "task_id": task_id,
        "phash": "989867679c986367",
        "has_vehicle": True,
        "has_plate": True,
        "quality": {
            "width": 1280,
            "height": 960,
            "blur_score": 392.79,
            "is_blurry": False,
            "brightness_mean": 122.88,
            "is_too_dark": False,
        },
        "detections": [
            {
                "label": "vehicle",
                "confidence": 0.94,
                "bbox": {"x1": 100.0, "y1": 120.0, "x2": 900.0, "y2": 780.0},
            },
            {
                "label": "license_plate",
                "confidence": 0.91,
                "bbox": {"x1": 410.0, "y1": 590.0, "x2": 580.0, "y2": 635.0},
            },
        ],
        "plates": [
            {
                "text": "AA1234BB",
                "raw_text": "AA1234BB",
                "normalized_text": "AA1234BB",
                "is_valid_ua_plate": True,
                "confidence": 0.985,
                "region": "Ukraine",
                "region_confidence": 0.992,
                "bbox": {"x1": 410.0, "y1": 590.0, "x2": 580.0, "y2": 635.0},
            }
        ],
        "processing_time_ms": 320,
        "status": "completed",
        "error": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Access control & rate limiting for car photo recognition submission
# ---------------------------------------------------------------------------


async def test_car_photo_recognition_allows_regular_resident(
    api_client, db_session, recognition_test_deps
):
    resident = await _create_user(
        db_session,
        phone_number="380501000001",
        telegram_id=10001,
        role=UserRole.RESIDENT,
        is_admin=False,
    )

    resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(resident.telegram_id),
            "chat_id": "10001",
            "status_message_id": "55",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )

    assert resp.status_code == 202
    assert len(recognition_test_deps["s3"].uploads) == 1
    assert len(recognition_test_deps["redis"].events_for("car_photo_recognition:tasks")) == 1


async def test_car_photo_recognition_rejects_unregistered_user(
    api_client, recognition_test_deps
):
    resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": "9999999",
            "chat_id": "9999999",
            "status_message_id": "56",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )

    assert resp.status_code == 403
    assert recognition_test_deps["s3"].uploads == []
    assert recognition_test_deps["redis"].streams == []


async def test_car_photo_recognition_enforces_5_photos_per_minute_per_user(
    api_client, db_session, recognition_test_deps
):
    resident_1 = await _create_user(
        db_session,
        phone_number="380501000011",
        telegram_id=10011,
        role=UserRole.RESIDENT,
        is_admin=False,
    )
    resident_2 = await _create_user(
        db_session,
        phone_number="380501000012",
        telegram_id=10012,
        role=UserRole.RESIDENT,
        is_admin=False,
    )

    for idx in range(5):
        resp = await api_client.post(
            "/api/telegram/car-photo-recognition",
            headers={"X-API-Key": "test-bot-api-key"},
            data={
                "telegram_id": str(resident_1.telegram_id),
                "chat_id": "10011",
                "status_message_id": str(10 + idx),
            },
            files={"photo": (f"car{idx}.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
        )
        assert resp.status_code == 202

    # 6th photo within 1 minute must be rejected with 429 and NOT upload/enqueue
    sixth = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(resident_1.telegram_id),
            "chat_id": "10011",
            "status_message_id": "99",
        },
        files={"photo": ("car6.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )
    assert sixth.status_code == 429
    assert "Retry-After" in sixth.headers
    assert len(recognition_test_deps["s3"].uploads) == 5

    # Another resident has an independent quota
    other = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(resident_2.telegram_id),
            "chat_id": "10012",
            "status_message_id": "100",
        },
        files={"photo": ("other.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )
    assert other.status_code == 202
    assert len(recognition_test_deps["s3"].uploads) == 6


async def test_car_photo_recognition_allows_admin_uploads_s3_and_enqueues_stream(
    api_client, db_session, recognition_test_deps
):
    admin = await _create_user(
        db_session,
        phone_number="380501000002",
        telegram_id=10002,
        role=UserRole.RESIDENT,
        is_admin=True,
    )

    resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(admin.telegram_id),
            "chat_id": "10002",
            "status_message_id": "77",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "queued"
    task_id = body["task_id"]

    # S3 uploaded with car-recognition/YYYY/MM/<task_id>.jpg
    assert len(recognition_test_deps["s3"].uploads) == 1
    s3_key, uploaded_bytes, content_type = recognition_test_deps["s3"].uploads[0]
    assert s3_key.startswith("car-recognition/")
    assert s3_key.endswith(f"/{task_id}.jpg")
    assert uploaded_bytes == b"\xff\xd8\xff\xe0fakejpeg"
    assert content_type == "image/jpeg"

    # Redis car_photo_recognition:tasks stream message follows vms-ml-worker TaskMessage contract
    worker_events = recognition_test_deps["redis"].events_for("car_photo_recognition:tasks")
    assert len(worker_events) == 1
    assert worker_events[0]["task_id"] == task_id
    assert worker_events[0]["s3_bucket"] == "test-vms-bucket"
    assert worker_events[0]["s3_key"] == s3_key
    assert worker_events[0]["created_at"].endswith("Z")

    # Persisted in DB as pending
    task = (
        await db_session.execute(
            select(CarPhotoRecognitionTask).where(CarPhotoRecognitionTask.task_id == task_id)
        )
    ).scalar_one()
    assert task.status == CarPhotoRecognitionStatus.PENDING
    assert task.user_id == admin.id
    assert task.chat_id == 10002
    assert task.status_message_id == 77


async def test_car_photo_recognition_allows_superadmin(
    api_client, db_session, recognition_test_deps
):
    superadmin = await _create_user(
        db_session,
        phone_number="380501000003",
        telegram_id=10003,
        role=UserRole.RESIDENT,
        is_admin=False,
        is_superadmin=True,
    )

    resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(superadmin.telegram_id),
            "chat_id": "10003",
            "status_message_id": "88",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )

    assert resp.status_code == 202


async def test_car_photo_recognition_rejects_guard_even_if_admin(
    api_client, db_session, recognition_test_deps
):
    guard_admin = await _create_user(
        db_session,
        phone_number="380501000004",
        telegram_id=10004,
        role=UserRole.GUARD,
        is_admin=True,
        is_superadmin=True,
    )

    resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(guard_admin.telegram_id),
            "chat_id": "10004",
            "status_message_id": "89",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")},
    )

    assert resp.status_code == 403
    assert recognition_test_deps["s3"].uploads == []
    assert recognition_test_deps["redis"].streams == []


# ---------------------------------------------------------------------------
# 2. Internal callback auth, idempotency & role-based car search detail level
# ---------------------------------------------------------------------------


async def test_recognition_callback_auth_checks(api_client, monkeypatch):
    payload = _sample_callback_payload("missing-task")

    resp_missing = await api_client.post("/api/internal/car-photo-recognition-callback", json=payload)
    assert resp_missing.status_code == 401

    resp_invalid = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "wrong-token"},
        json=payload,
    )
    assert resp_invalid.status_code == 403

    monkeypatch.setattr(settings, "CAR_RECOGNITION_CALLBACK_TOKEN", "")
    resp_unconfigured = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "anything"},
        json=payload,
    )
    assert resp_unconfigured.status_code == 403


async def test_recognition_callback_is_idempotent_and_returns_detailed_card_for_admin(
    api_client, db_session, recognition_test_deps
):
    building = Building(address="вул. Замковецька, 102")
    apartment = Apartment(number="42", building=building)
    db_session.add_all([building, apartment])
    await db_session.flush()

    owner = await _create_user(
        db_session,
        phone_number="380501000099",
        telegram_id=20099,
        full_name="Іван Петренко",
        apartment=apartment,
        is_admin=False,
    )
    admin = await _create_user(
        db_session,
        phone_number="380501000010",
        telegram_id=20010,
        is_admin=True,
    )
    car = Car(plate_number="АА 1234 ВВ", owner=owner)  # Cyrillic + spaces -> normalized AA1234BB
    db_session.add(car)
    await db_session.commit()

    submit_resp = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={
            "telegram_id": str(admin.telegram_id),
            "chat_id": "20010",
            "status_message_id": "101",
        },
        files={"photo": ("car.jpg", b"\xff\xd8\xff\xe0data", "image/jpeg")},
    )
    task_id = submit_resp.json()["task_id"]

    callback_body = _sample_callback_payload(task_id)

    first = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=callback_body,
    )
    assert first.status_code == 200
    assert first.json()["status"] == "ok"

    # Second (duplicate) callback -> 200 OK, NO extra event published
    second = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=callback_body,
    )
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"

    bot_events = recognition_test_deps["redis"].events_for("vms_stream")
    assert len(bot_events) == 1
    evt = bot_events[0]
    assert evt["event"] == "car_photo_recognition_result"
    assert evt["outcome"] == "recognized"
    assert evt["chat_id"] == 20010
    assert evt["status_message_id"] == 101
    assert evt["requester"]["is_admin"] is True

    card = evt["car_search_result"]
    assert card["found"] is True
    assert card["type"] == "resident"
    assert card["plate"] == "AA1234BB"
    assert card["info"]["building"] == "вул. Замковецька, 102"
    assert card["info"]["apartment"] == "42"
    assert card["info"]["owner"] == "Іван Петренко"
    assert card["info"]["phone"] == "380501000099"
    assert card["info"]["owner_telegram_id"] == 20099

    task = (
        await db_session.execute(
            select(CarPhotoRecognitionTask).where(CarPhotoRecognitionTask.task_id == task_id)
        )
    ).scalar_one()
    assert task.status == CarPhotoRecognitionStatus.COMPLETED
    assert task.phash == "989867679c986367"
    assert task.recognized_plate == "AA1234BB"
    assert task.plate_confidence == pytest.approx(0.985)


async def test_recognition_callback_strips_pii_for_regular_resident_requester(
    api_client, db_session, recognition_test_deps
):
    building = Building(address="вул. Замковецька, 104")
    apartment = Apartment(number="15", building=building)
    db_session.add_all([building, apartment])
    await db_session.flush()

    owner = await _create_user(
        db_session,
        phone_number="380501000088",
        telegram_id=20088,
        full_name="Олена Коваленко",
        apartment=apartment,
    )
    resident_requester = await _create_user(
        db_session,
        phone_number="380501000077",
        telegram_id=20077,
        is_admin=False,
        is_superadmin=False,
    )
    db_session.add(Car(plate_number="AA1234BB", owner=owner))
    pending_task = CarPhotoRecognitionTask(
        task_id="resident-task-1",
        user_id=resident_requester.id,
        chat_id=20077,
        status_message_id=155,
        s3_bucket="test-vms-bucket",
        s3_key="car-recognition/2026/12/resident-task-1.jpg",
        status=CarPhotoRecognitionStatus.PENDING,
    )
    db_session.add(pending_task)
    await db_session.commit()

    resp = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=_sample_callback_payload("resident-task-1"),
    )
    assert resp.status_code == 200

    bot_events = recognition_test_deps["redis"].events_for("vms_stream")
    assert len(bot_events) == 1
    evt = bot_events[0]
    assert evt["outcome"] == "recognized"
    assert evt["requester"]["is_admin"] is False
    info = evt["car_search_result"]["info"]
    assert info["building"] == "вул. Замковецька, 104"
    assert info["owner_telegram_id"] == 20088
    assert "apartment" not in info
    assert "owner" not in info
    assert "phone" not in info


async def test_recognition_callback_unknown_task_returns_404(api_client):
    resp = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=_sample_callback_payload("non-existent-task-id"),
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 3. Best plate selection & confidence threshold
# ---------------------------------------------------------------------------


def test_select_best_plate_prioritizes_valid_ua_plate():
    plates = [
        PlateSchema(text="XX999", normalized_text="XX999", is_valid_ua_plate=False, confidence=0.95),
        PlateSchema(text="AA1234BB", normalized_text="AA1234BB", is_valid_ua_plate=True, confidence=0.88),
        PlateSchema(text="KA5555TT", normalized_text="KA5555TT", is_valid_ua_plate=True, confidence=0.92),
    ]
    best = select_best_plate(plates)
    assert best is not None
    assert best.normalized_text == "KA5555TT"
    assert best.confidence == pytest.approx(0.92)


def test_select_best_plate_falls_back_to_highest_confidence_when_no_valid_ua():
    plates = [
        PlateSchema(text="EU123", normalized_text="EU123", is_valid_ua_plate=False, confidence=0.61),
        PlateSchema(text="DE9999", normalized_text="DE9999", is_valid_ua_plate=False, confidence=0.82),
    ]
    best = select_best_plate(plates)
    assert best is not None
    assert best.normalized_text == "DE9999"


# ---------------------------------------------------------------------------
# 4. DB plate lookup (Cyrillic / Latin normalization, resident, pass, parking, not found)
# ---------------------------------------------------------------------------


async def test_lookup_plate_cyrillic_latin_resident_car(db_session):
    resident = await _create_user(
        db_session,
        phone_number="380502000001",
        telegram_id=30001,
    )
    car = Car(plate_number="ка 7777 ек", owner=resident)
    db_session.add(car)
    await db_session.commit()

    res_latin = await lookup_plate_in_db(db_session, "KA7777EK")
    assert res_latin.match_kind == PlateMatchKind.RESIDENT
    assert res_latin.normalized_plate == "KA7777EK"

    res_cyr = await lookup_plate_in_db(db_session, "КА 7777 ЕК")
    assert res_cyr.match_kind == PlateMatchKind.RESIDENT
    assert res_cyr.normalized_plate == "KA7777EK"


async def test_lookup_car_search_card_active_guest_pass_and_parking(db_session):
    building = Building(address="вул. Липинського, 5")
    apartment = Apartment(number="7", building=building)
    db_session.add_all([building, apartment])
    await db_session.flush()

    resident = await _create_user(
        db_session,
        phone_number="380502000002",
        telegram_id=30002,
        apartment=apartment,
    )
    now = datetime.now(timezone.utc)
    req = GuestRequest(
        user_id=resident.id,
        type=RequestType.GUEST_CAR,
        value="аа 4455 вв",
        status=RequestStatus.NEW,
        created_at=now,
    )
    parking_req = GuestParkingRequest(
        user_id=resident.id,
        license_plate="BC8888CO",
        status=ParkingStatus.parked,
    )
    db_session.add_all([req, parking_req])
    await db_session.commit()

    # Guest request card (admin detailed vs resident restricted)
    guest_admin = await lookup_car_search_card(db_session, "AA4455BB", include_detailed_info=True)
    assert guest_admin["found"] is True
    assert guest_admin["type"] == "guest"
    assert guest_admin["info"]["request_type"] == "guest_car"
    assert guest_admin["info"]["building"] == "вул. Липинського, 5"
    assert guest_admin["info"]["apartment"] == "7"
    assert guest_admin["info"]["phone"] == "380502000002"

    guest_res = await lookup_car_search_card(db_session, "AA4455BB", include_detailed_info=False)
    assert guest_res["found"] is True
    assert guest_res["info"]["building"] == "вул. Липинського, 5"
    assert "apartment" not in guest_res["info"]
    assert "phone" not in guest_res["info"]

    # Active guest parking card (Cyrillic lookup)
    parking_card = await lookup_car_search_card(db_session, "ВС8888СО", include_detailed_info=True)
    assert parking_card["found"] is True
    assert parking_card["type"] == "guest"
    assert parking_card["info"]["request_type"] == "guest_parking"

    # Not found card
    missing = await lookup_car_search_card(db_session, "ZZ9999ZZ", include_detailed_info=True)
    assert missing["found"] is False
    assert missing["type"] is None


async def test_lookup_plate_completed_vs_expired_and_not_found(db_session):
    resident = await _create_user(
        db_session,
        phone_number="380502000004",
        telegram_id=30004,
    )
    now = datetime.now(timezone.utc)
    completed_req = GuestRequest(
        user_id=resident.id,
        type=RequestType.GUEST_CAR,
        value="AI1111AI",
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(minutes=30),
    )
    expired_req = GuestRequest(
        user_id=resident.id,
        type=RequestType.GUEST_CAR,
        value="AI2222AI",
        status=RequestStatus.EXPIRED,
        created_at=now - timedelta(hours=10),
    )
    db_session.add_all([completed_req, expired_req])
    await db_session.commit()

    res_completed = await lookup_plate_in_db(db_session, "AI1111AI")
    assert res_completed.match_kind == PlateMatchKind.COMPLETED_PASS
    assert res_completed.completed_at is not None

    res_expired = await lookup_plate_in_db(db_session, "AI2222AI")
    assert res_expired.match_kind == PlateMatchKind.NOT_FOUND

    res_missing = await lookup_plate_in_db(db_session, "ZZ9999ZZ")
    assert res_missing.match_kind == PlateMatchKind.NOT_FOUND


# ---------------------------------------------------------------------------
# 5. Fallback formatting & manual search prompts (low confidence, no vehicle, failed, timeout)
# ---------------------------------------------------------------------------


async def test_callback_scenario_guest_and_not_found_car_search_payloads(
    api_client, db_session, recognition_test_deps
):
    admin = await _create_user(
        db_session,
        phone_number="380503000001",
        telegram_id=40001,
        is_admin=True,
    )
    active_req = GuestRequest(
        user_id=admin.id,
        type=RequestType.GUEST_CAR,
        value="KA9090KA",
        status=RequestStatus.NEW,
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(active_req)
    await db_session.commit()

    # 1) Active guest pass
    r1 = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={"telegram_id": "40001", "chat_id": "40001", "status_message_id": "201"},
        files={"photo": ("p1.jpg", b"jpeg1", "image/jpeg")},
    )
    t1 = r1.json()["task_id"]
    p1 = _sample_callback_payload(
        t1,
        plates=[
            {
                "text": "KA9090KA",
                "normalized_text": "KA9090KA",
                "is_valid_ua_plate": True,
                "confidence": 0.912,
            }
        ],
    )
    await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=p1,
    )

    # 2) Not found
    r2 = await api_client.post(
        "/api/telegram/car-photo-recognition",
        headers={"X-API-Key": "test-bot-api-key"},
        data={"telegram_id": "40001", "chat_id": "40001", "status_message_id": "202"},
        files={"photo": ("p2.jpg", b"jpeg2", "image/jpeg")},
    )
    t2 = r2.json()["task_id"]
    p2 = _sample_callback_payload(
        t2,
        plates=[
            {
                "text": "BH0000BH",
                "normalized_text": "BH0000BH",
                "is_valid_ua_plate": True,
                "confidence": 0.85,
            }
        ],
    )
    await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=p2,
    )

    events = recognition_test_deps["redis"].events_for("vms_stream")
    assert len(events) == 2
    assert events[0]["outcome"] == "recognized"
    assert events[0]["car_search_result"]["found"] is True
    assert events[0]["car_search_result"]["type"] == "guest"
    assert events[0]["car_search_result"]["plate"] == "KA9090KA"

    assert events[1]["outcome"] == "recognized"
    assert events[1]["car_search_result"]["found"] is False
    assert events[1]["car_search_result"]["plate"] == "BH0000BH"


def test_formatter_low_confidence_with_blurry_dark_and_manual_search_prompt():
    best = PlateSchema(
        text="AA1234BB",
        normalized_text="AA1234BB",
        is_valid_ua_plate=True,
        confidence=0.542,
    )
    payload = CarPhotoRecognitionCallbackPayload(
        task_id="t-low",
        has_vehicle=True,
        has_plate=True,
        quality=ImageQualitySchema(
            width=1280,
            height=960,
            blur_score=15.0,
            is_blurry=True,
            brightness_mean=20.0,
            is_too_dark=True,
        ),
        plates=[best],
        processing_time_ms=410,
        status="completed",
    )

    admin_text = format_recognition_fallback_message(
        payload,
        best_plate=best,
        min_confidence=0.75,
        include_diagnostics=True,
    )
    assert "номер не вдалося впевнено розпізнати" in admin_text
    assert "AA1234BB (54.2%), нижче порогу 75%" in admin_text
    assert "розмите" in admin_text
    assert "темне" in admin_text
    assert "вручну" in admin_text

    resident_text = format_recognition_fallback_message(
        payload,
        best_plate=best,
        min_confidence=0.75,
        include_diagnostics=False,
    )
    assert "Найкращий кандидат" not in resident_text
    assert "вручну" in resident_text


def test_formatter_no_vehicle_and_worker_failed_and_timeout_suggest_manual_search():
    no_veh = format_recognition_fallback_message(
        CarPhotoRecognitionCallbackPayload(
            task_id="t-noveh",
            has_vehicle=False,
            has_plate=False,
            plates=[],
            processing_time_ms=190,
            status="completed",
        ),
        best_plate=None,
        min_confidence=0.75,
    )
    assert "На фото не виявлено автомобіля" in no_veh
    assert "вручну" in no_veh

    failed_admin = format_recognition_fallback_message(
        CarPhotoRecognitionCallbackPayload(
            task_id="t-fail",
            has_vehicle=False,
            has_plate=False,
            plates=[],
            processing_time_ms=50,
            status="failed",
            error="s3_download_failed: 404 Not Found",
        ),
        best_plate=None,
        min_confidence=0.75,
        include_diagnostics=True,
    )
    assert "Не вдалося розпізнати фото" in failed_admin
    assert "s3_download_failed: 404 Not Found" in failed_admin
    assert "вручну" in failed_admin

    failed_resident = format_recognition_fallback_message(
        CarPhotoRecognitionCallbackPayload(
            task_id="t-fail-2",
            has_vehicle=False,
            has_plate=False,
            plates=[],
            processing_time_ms=50,
            status="failed",
            error="internal stacktrace",
        ),
        best_plate=None,
        min_confidence=0.75,
        include_diagnostics=False,
    )
    assert "internal stacktrace" not in failed_resident
    assert "вручну" in failed_resident

    timeout_msg = format_recognition_timeout_message()
    assert "недоступний" in timeout_msg
    assert "вручну" in timeout_msg


async def test_timeout_marks_pending_tasks_and_blocks_late_callback(
    api_client, db_session, recognition_test_deps
):
    admin = await _create_user(
        db_session,
        phone_number="380503000009",
        telegram_id=40009,
        is_admin=True,
    )
    old_task = CarPhotoRecognitionTask(
        task_id="timed-out-task-1",
        user_id=admin.id,
        chat_id=40009,
        status_message_id=301,
        s3_bucket="test-vms-bucket",
        s3_key="car-recognition/2026/11/timed-out-task-1.jpg",
        status=CarPhotoRecognitionStatus.PENDING,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=120),
    )
    db_session.add(old_task)
    await db_session.commit()

    expired = await expire_timed_out_tasks(db_session, timeout_seconds=90)
    assert len(expired) == 1
    assert expired[0].task_id == "timed-out-task-1"
    assert expired[0].status == CarPhotoRecognitionStatus.TIMED_OUT

    late_resp = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=_sample_callback_payload("timed-out-task-1"),
    )
    assert late_resp.status_code == 200
    assert late_resp.json()["status"] == "duplicate"
    assert recognition_test_deps["redis"].events_for("vms_stream") == []


def test_botocore_config_sets_oci_compatible_checksum_options():
    cfg = _build_botocore_config(use_path_style=True)
    assert cfg.signature_version == "s3v4"
    assert cfg.s3 == {"addressing_style": "path"}
    assert cfg.request_checksum_calculation == "when_required"
    assert cfg.response_checksum_validation == "when_required"


def _make_eligibility_payload(
    *,
    width: int = 1000,
    height: int = 1000,
    detections: list[DetectionSchema] | None = None,
    plates: list[PlateSchema] | None = None,
    status: str = "completed",
) -> CarPhotoRecognitionCallbackPayload:
    return CarPhotoRecognitionCallbackPayload(
        task_id="elig-1",
        has_vehicle=True,
        has_plate=bool(plates),
        quality=ImageQualitySchema(
            width=width,
            height=height,
            blur_score=1200.0,
            is_blurry=False,
            brightness_mean=120.0,
            is_too_dark=False,
        ),
        detections=detections if detections is not None else [],
        plates=plates if plates is not None else [],
        processing_time_ms=150,
        status=status,
    )


def test_complaint_eligibility_accepts_full_car_with_context_and_raw_dict():
    plate_bbox = BBoxSchema(x1=350, y1=580, x2=500, y2=620)  # 15% width, 0.6% area
    car_bbox = BBoxSchema(x1=150, y1=250, x2=750, y2=750)  # 30% area
    payload = _make_eligibility_payload(
        detections=[
            DetectionSchema(label="car", confidence=0.95, bbox=car_bbox),
            DetectionSchema(label="license_plate", confidence=0.90, bbox=plate_bbox),
        ],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.98,
                bbox=plate_bbox,
            )
        ],
    )

    from_model = evaluate_complaint_photo_eligibility(payload)
    assert from_model.is_eligible is True
    assert from_model.reason is None
    assert from_model.hint_text is None
    assert from_model.metrics.plate_width_ratio == pytest.approx(0.15)
    assert from_model.metrics.plate_area_ratio == pytest.approx(0.006)
    assert from_model.metrics.vehicle_area_ratio == pytest.approx(0.30)

    from_dict = evaluate_complaint_photo_eligibility(payload.model_dump(mode="json"))
    assert from_dict == from_model


def test_complaint_eligibility_rejects_fullscreen_plate():
    plate_bbox = BBoxSchema(x1=100, y1=400, x2=900, y2=600)  # 80% width, 16% area
    car_bbox = BBoxSchema(x1=0, y1=100, x2=1000, y2=900)
    payload = _make_eligibility_payload(
        detections=[DetectionSchema(label="car", confidence=0.90, bbox=car_bbox)],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.99,
                bbox=plate_bbox,
            )
        ],
    )

    res = evaluate_complaint_photo_eligibility(payload)
    assert res.is_eligible is False
    assert res.reason == ComplaintPhotoRejectionReason.PLATE_TOO_LARGE
    assert res.hint_text is not None and "здалеку" in res.hint_text
    assert res.metrics.plate_width_ratio == pytest.approx(0.8)


def test_complaint_eligibility_rejects_plate_without_detected_vehicle():
    plate_bbox = BBoxSchema(x1=350, y1=450, x2=600, y2=510)
    payload = _make_eligibility_payload(
        detections=[DetectionSchema(label="license_plate", confidence=0.95, bbox=plate_bbox)],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.99,
                bbox=plate_bbox,
            )
        ],
    )

    res = evaluate_complaint_photo_eligibility(payload)
    assert res.is_eligible is False
    assert res.reason == ComplaintPhotoRejectionReason.NO_VEHICLE_DETECTED
    assert res.hint_text is not None


def test_complaint_eligibility_rejects_plate_outside_vehicle_box():
    car_bbox = BBoxSchema(x1=50, y1=100, x2=350, y2=400)
    plate_bbox = BBoxSchema(x1=700, y1=700, x2=850, y2=740)
    payload = _make_eligibility_payload(
        detections=[DetectionSchema(label="car", confidence=0.93, bbox=car_bbox)],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.96,
                bbox=plate_bbox,
            )
        ],
    )

    res = evaluate_complaint_photo_eligibility(payload)
    assert res.is_eligible is False
    assert res.reason == ComplaintPhotoRejectionReason.PLATE_NOT_ON_VEHICLE
    assert res.hint_text is not None


def test_complaint_eligibility_rejects_vehicle_too_close():
    # Plate is modest (20% width), but car covers 85% of the frame (no parking context visible).
    car_bbox = BBoxSchema(x1=20, y1=50, x2=970, y2=945)  # ~85% area
    plate_bbox = BBoxSchema(x1=400, y1=550, x2=600, y2=600)  # 20% width, 1% area
    payload = _make_eligibility_payload(
        detections=[DetectionSchema(label="car", confidence=0.96, bbox=car_bbox)],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.97,
                bbox=plate_bbox,
            )
        ],
    )

    res = evaluate_complaint_photo_eligibility(payload)
    assert res.is_eligible is False
    assert res.reason == ComplaintPhotoRejectionReason.VEHICLE_TOO_CLOSE
    assert res.metrics.vehicle_area_ratio is not None and res.metrics.vehicle_area_ratio > 0.75
    assert res.hint_text is not None and "місце паркування" in res.hint_text


def test_complaint_eligibility_picks_tightest_matching_vehicle():
    # Two overlapping cars: large foreground car (80% area) and target car (18% area) containing plate.
    large_car = BBoxSchema(x1=0, y1=100, x2=900, y2=990)
    target_car = BBoxSchema(x1=200, y1=200, x2=650, y2=600)  # 18% area
    plate_bbox = BBoxSchema(x1=320, y1=450, x2=470, y2=490)
    payload = _make_eligibility_payload(
        detections=[
            DetectionSchema(label="car", confidence=0.97, bbox=large_car),
            DetectionSchema(label="car", confidence=0.92, bbox=target_car),
        ],
        plates=[
            PlateSchema(
                text="KA8697OO",
                normalized_text="KA8697OO",
                is_valid_ua_plate=True,
                confidence=0.99,
                bbox=plate_bbox,
            )
        ],
    )

    res = evaluate_complaint_photo_eligibility(payload)
    assert res.is_eligible is True
    assert res.metrics.vehicle_area_ratio == pytest.approx(0.18)


def test_complaint_eligibility_handles_invalid_and_missing_inputs():
    assert (
        evaluate_complaint_photo_eligibility(None).reason
        == ComplaintPhotoRejectionReason.INVALID_PAYLOAD
    )
    assert (
        evaluate_complaint_photo_eligibility({"bad": "data"}).reason
        == ComplaintPhotoRejectionReason.INVALID_PAYLOAD
    )
    assert (
        evaluate_complaint_photo_eligibility(_make_eligibility_payload(status="failed")).reason
        == ComplaintPhotoRejectionReason.INVALID_PAYLOAD
    )
    missing_dims = _make_eligibility_payload(width=0, height=0)
    assert (
        evaluate_complaint_photo_eligibility(missing_dims).reason
        == ComplaintPhotoRejectionReason.MISSING_IMAGE_DIMENSIONS
    )
    missing_plate_bbox = _make_eligibility_payload(
        detections=[
            DetectionSchema(label="car", confidence=0.95, bbox=BBoxSchema(x1=100, y1=100, x2=500, y2=500))
        ],
        plates=[
            PlateSchema(
                text="AA1234BB",
                normalized_text="AA1234BB",
                is_valid_ua_plate=True,
                confidence=0.95,
                bbox=None,
            )
        ],
    )
    assert (
        evaluate_complaint_photo_eligibility(missing_plate_bbox).reason
        == ComplaintPhotoRejectionReason.MISSING_PLATE_BBOX
    )
