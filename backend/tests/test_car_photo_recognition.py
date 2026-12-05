import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from src.config import settings
from src.database import get_db, get_redis
from src.main import app
from src.models.car import Car
from src.models.car_photo_recognition import (
    CarPhotoRecognitionStatus,
    CarPhotoRecognitionTask,
)
from src.models.parking import GuestParkingRequest, ParkingStatus
from src.models.request import GuestRequest, RequestStatus, RequestType
from src.models.user import User, UserRole
from src.schemas.car_photo_recognition import (
    CarPhotoRecognitionCallbackPayload,
    ImageQualitySchema,
    PlateSchema,
)
from src.services.car_photo_recognition.formatter import format_recognition_result_message
from src.services.car_photo_recognition.plate_matcher import (
    PlateMatchKind,
    lookup_plate_in_db,
    select_best_plate,
)
from src.services.car_photo_recognition.task_store import expire_timed_out_tasks
from src.services.s3 import get_s3_client


class FakeRedis:
    def __init__(self) -> None:
        self.streams: list[tuple[str, dict]] = []

    async def xadd(self, stream_name: str, fields: dict) -> str:
        self.streams.append((stream_name, fields))
        return f"{len(self.streams)}-0"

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
    role: UserRole = UserRole.RESIDENT,
    is_admin: bool = False,
    is_superadmin: bool = False,
    is_deleted: bool = False,
) -> User:
    user = User(
        phone_number=phone_number,
        role=role,
        full_name=f"User {phone_number}",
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
# 1. Access control for car photo recognition submission
# ---------------------------------------------------------------------------


async def test_car_photo_recognition_rejects_regular_resident(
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

    assert resp.status_code == 403
    assert recognition_test_deps["s3"].uploads == []
    assert recognition_test_deps["redis"].streams == []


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
        role=UserRole.GUARD,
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


# ---------------------------------------------------------------------------
# 2. Internal callback auth & idempotency
# ---------------------------------------------------------------------------


async def test_recognition_callback_auth_checks(api_client, monkeypatch):
    payload = _sample_callback_payload("missing-task")

    # Missing header -> 401
    resp_missing = await api_client.post("/api/internal/car-photo-recognition-callback", json=payload)
    assert resp_missing.status_code == 401

    # Invalid token -> 403
    resp_invalid = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "wrong-token"},
        json=payload,
    )
    assert resp_invalid.status_code == 403

    # Unconfigured server token -> 403
    monkeypatch.setattr(settings, "CAR_RECOGNITION_CALLBACK_TOKEN", "")
    resp_unconfigured = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "anything"},
        json=payload,
    )
    assert resp_unconfigured.status_code == 403


async def test_recognition_callback_is_idempotent_and_saves_phash(
    api_client, db_session, recognition_test_deps
):
    admin = await _create_user(
        db_session,
        phone_number="380501000010",
        telegram_id=20010,
        is_admin=True,
    )
    car = Car(plate_number="АА 1234 ВВ", owner=admin)  # Cyrillic + spaces -> normalized AA1234BB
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

    # First callback -> 200 OK, publishes 1 event to vms_stream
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
    assert evt["chat_id"] == 20010
    assert evt["status_message_id"] == 101
    assert "AA1234BB" in evt["text"]
    assert "98.5%" in evt["text"]
    assert "Авто зареєстроване в базі ЖК" in evt["text"]
    assert "320 мс" in evt["text"]

    # Check DB persisted phash and completed status
    task = (
        await db_session.execute(
            select(CarPhotoRecognitionTask).where(CarPhotoRecognitionTask.task_id == task_id)
        )
    ).scalar_one()
    assert task.status == CarPhotoRecognitionStatus.COMPLETED
    assert task.phash == "989867679c986367"
    assert task.recognized_plate == "AA1234BB"
    assert task.plate_confidence == pytest.approx(0.985)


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
    # Stored with Cyrillic letters and spaces; Car before_insert normalizes to Latin
    car = Car(plate_number="ка 7777 ек", owner=resident)
    db_session.add(car)
    await db_session.commit()

    # Lookup with Latin and Cyrillic inputs
    res_latin = await lookup_plate_in_db(db_session, "KA7777EK")
    assert res_latin.match_kind == PlateMatchKind.RESIDENT
    assert res_latin.normalized_plate == "KA7777EK"

    res_cyr = await lookup_plate_in_db(db_session, "КА 7777 ЕК")
    assert res_cyr.match_kind == PlateMatchKind.RESIDENT
    assert res_cyr.normalized_plate == "KA7777EK"


async def test_lookup_plate_active_guest_pass_with_cyrillic_in_db(db_session):
    resident = await _create_user(
        db_session,
        phone_number="380502000002",
        telegram_id=30002,
    )
    now = datetime.now(timezone.utc)
    # Simulate an unnormalized Cyrillic value in guest_requests
    req = GuestRequest(
        user_id=resident.id,
        type=RequestType.GUEST_CAR,
        value="аа 4455 вв",
        status=RequestStatus.NEW,
        created_at=now,
    )
    db_session.add(req)
    await db_session.commit()

    result = await lookup_plate_in_db(db_session, "AA4455BB")
    assert result.match_kind == PlateMatchKind.ACTIVE_PASS
    assert result.valid_until is not None
    assert result.valid_until > now


async def test_lookup_plate_active_guest_parking(db_session):
    resident = await _create_user(
        db_session,
        phone_number="380502000003",
        telegram_id=30003,
    )
    parking_req = GuestParkingRequest(
        user_id=resident.id,
        license_plate="BC8888CO",
        status=ParkingStatus.parked,
    )
    db_session.add(parking_req)
    await db_session.commit()

    result = await lookup_plate_in_db(db_session, "ВС8888СО")  # Cyrillic input
    assert result.match_kind == PlateMatchKind.ACTIVE_PARKING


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
# 5. Formatting & end-to-end scenarios (low confidence, blurry, no vehicle, failed, timeout)
# ---------------------------------------------------------------------------


async def test_callback_scenario_not_found_and_active_pass_formatting(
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

    # 1) Active pass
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
    assert "KA9090KA (точність: 91.2%)" in events[0]["text"]
    assert "Є активна перепустка (дійсна до" in events[0]["text"]
    assert "BH0000BH (точність: 85.0%)" in events[1]["text"]
    assert "Авто відсутнє в базі та активних перепустках" in events[1]["text"]


def test_formatter_low_confidence_with_blurry_and_dark_hints():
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

    text = format_recognition_result_message(
        payload,
        best_plate=best,
        lookup_result=None,
        min_confidence=0.75,
    )

    assert "номер не вдалося впевнено розпізнати" in text
    assert "AA1234BB (54.2%), нижче порогу 75%" in text
    assert "розмите" in text
    assert "темне" in text
    assert "410 мс" in text


def test_formatter_no_vehicle_scenario():
    payload = CarPhotoRecognitionCallbackPayload(
        task_id="t-noveh",
        has_vehicle=False,
        has_plate=False,
        plates=[],
        processing_time_ms=190,
        status="completed",
    )

    text = format_recognition_result_message(
        payload,
        best_plate=None,
        lookup_result=None,
        min_confidence=0.75,
    )

    assert "На фото не виявлено автомобіля" in text
    assert "190 мс" in text


def test_formatter_worker_failed_scenario():
    payload = CarPhotoRecognitionCallbackPayload(
        task_id="t-fail",
        has_vehicle=False,
        has_plate=False,
        plates=[],
        processing_time_ms=50,
        status="failed",
        error="s3_download_failed: 404 Not Found",
    )

    text = format_recognition_result_message(
        payload,
        best_plate=None,
        lookup_result=None,
        min_confidence=0.75,
    )

    assert "Не вдалося обробити фото" in text
    assert "s3_download_failed: 404 Not Found" in text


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

    # Late callback returns 200 duplicate and does not send another message
    late_resp = await api_client.post(
        "/api/internal/car-photo-recognition-callback",
        headers={"X-Internal-Token": "super-secret-ml-token"},
        json=_sample_callback_payload("timed-out-task-1"),
    )
    assert late_resp.status_code == 200
    assert late_resp.json()["status"] == "duplicate"
    assert recognition_test_deps["redis"].events_for("vms_stream") == []
