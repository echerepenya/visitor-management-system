from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from src.admin.car_complaint_admin import (
    CarComplaintAdmin,
    format_complaint_photo,
    format_complaint_reports,
    format_resident_info,
)
from src.admin.settings_admin import (
    filter_valid_recipient_ids,
    get_complaint_recipient_candidates,
)
from src.config import settings
from src.database import get_db, get_redis
from src.main import app
from src.models.apartment import Apartment
from src.models.building import Building
from src.models.car import Car
from src.models.car_complaint import CarComplaint, CarComplaintReport
from src.models.car_photo_recognition import (
    CarPhotoRecognitionStatus,
    CarPhotoRecognitionTask,
)
from src.models.request import GuestRequest, RequestStatus, RequestType
from src.models.system_settings import SystemSettings
from src.models.user import User, UserRole
from src.models.user_activity_log import UserActivityLog
from src.services.s3 import S3StorageClient, build_car_complaint_s3_key, get_s3_client

from tests.test_car_photo_recognition import FakeRedis, FakeS3Client


class ComplaintFakeS3Client(FakeS3Client):
    def __init__(self, bucket: str = "test-vms-bucket", copy_error: Exception | None = None) -> None:
        super().__init__(bucket=bucket)
        self.copies: list[tuple[str | None, str, str]] = []
        self.copy_error = copy_error

    async def copy_object(
        self,
        source_key: str,
        dest_key: str,
        *,
        source_bucket: str | None = None,
    ) -> str:
        if self.copy_error is not None:
            raise self.copy_error
        self.copies.append((source_bucket, source_key, dest_key))
        return dest_key

    def generate_presigned_url(
        self,
        key: str,
        *,
        expires_in: int = 900,
        bucket: str | None = None,
    ) -> str:
        return f"https://s3.example/{bucket or self.bucket}/{key}?expires={expires_in}"


def _eligible_result_payload(task_id: str, plate: str = "AA9999ZZ") -> dict:
    return {
        "task_id": task_id,
        "status": "completed",
        "processing_time_ms": 210,
        "phash": "abcdef0123456789",
        "quality": {
            "width": 1600,
            "height": 1200,
            "blur_score": 120.0,
            "is_blurry": False,
            "brightness_mean": 115.0,
            "is_too_dark": False,
        },
        "has_vehicle": True,
        "has_plate": True,
        "detections": [
            {
                "label": "car",
                "confidence": 0.94,
                "bbox": {"x1": 400, "y1": 400, "x2": 1100, "y2": 850},
            }
        ],
        "plates": [
            {
                "text": plate,
                "raw_text": plate,
                "normalized_text": plate,
                "confidence": 0.96,
                "is_valid_ua_plate": True,
                "bbox": {"x1": 650, "y1": 700, "x2": 800, "y2": 735},
            }
        ],
        "error": None,
    }


def _too_close_result_payload(task_id: str, plate: str = "AA9999ZZ") -> dict:
    return {
        "task_id": task_id,
        "status": "completed",
        "processing_time_ms": 210,
        "phash": "1111222233334444",
        "quality": {
            "width": 1000,
            "height": 800,
            "blur_score": 120.0,
            "is_blurry": False,
            "brightness_mean": 115.0,
            "is_too_dark": False,
        },
        "has_vehicle": True,
        "has_plate": True,
        "detections": [
            {
                "label": "car",
                "confidence": 0.94,
                "bbox": {"x1": 10, "y1": 10, "x2": 990, "y2": 790},
            }
        ],
        "plates": [
            {
                "text": plate,
                "raw_text": plate,
                "normalized_text": plate,
                "confidence": 0.96,
                "is_valid_ua_plate": True,
                "bbox": {"x1": 200, "y1": 350, "x2": 800, "y2": 500},
            }
        ],
        "error": None,
    }


async def _seed_resident(
    db_session,
    *,
    phone: str,
    telegram_id: int,
    full_name: str = "Іван Мешканець",
    role: UserRole = UserRole.RESIDENT,
    is_deleted: bool = False,
) -> User:
    building = (await db_session.execute(select(Building).limit(1))).scalars().first()
    if building is None:
        building = Building(address="вул. Замковецька, 102")
        db_session.add(building)
        await db_session.flush()

    apt = Apartment(number=str(telegram_id)[-2:], building_id=building.id)
    db_session.add(apt)
    await db_session.flush()

    user = User(
        phone_number=phone,
        full_name=full_name,
        role=role,
        apartment_id=apt.id,
        is_deleted=is_deleted,
    )
    db_session.add(user)
    await db_session.flush()
    user.telegram_id = telegram_id
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _seed_task(
    db_session,
    *,
    user: User,
    task_id: str,
    plate: str = "AA9999ZZ",
    confidence: float = 0.96,
    status: CarPhotoRecognitionStatus = CarPhotoRecognitionStatus.COMPLETED,
    payload: dict | None = None,
    created_at: datetime | None = None,
) -> CarPhotoRecognitionTask:
    task = CarPhotoRecognitionTask(
        task_id=task_id,
        user_id=user.id,
        chat_id=user.telegram_id or 1000,
        status_message_id=500,
        s3_bucket="test-vms-bucket",
        s3_key=f"car-recognition/2026/12/{task_id}.jpg",
        status=status,
        phash="abcdef0123456789",
        has_vehicle=True,
        has_plate=True,
        recognized_plate=plate,
        plate_confidence=confidence,
        result_payload=payload if payload is not None else _eligible_result_payload(task_id, plate),
    )
    if created_at is not None:
        task.created_at = created_at
    db_session.add(task)
    await db_session.commit()
    await db_session.refresh(task)
    return task


@pytest.fixture
def api_client_overrides(db_session, monkeypatch):
    fake_redis = FakeRedis()
    fake_s3 = ComplaintFakeS3Client()
    monkeypatch.setattr(settings, "CAR_RECOGNITION_CALLBACK_TOKEN", "test-callback-token")
    monkeypatch.setenv("API_KEY", "test-api-key")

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
        yield fake_redis, fake_s3
    finally:
        app.dependency_overrides.clear()


# --- S3 helpers ---


def test_build_car_complaint_s3_key_uses_claims_prefix():
    dt = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)
    assert build_car_complaint_s3_key(42, now=dt) == "claims/2026/12/42.jpg"


async def test_s3_client_copy_object_and_presigned_url():
    client = S3StorageClient(
        endpoint_url="https://example.compat.oraclecloud.com",
        region="eu-frankfurt-1",
        bucket="vms-prod",
        access_key_id="key",
        secret_access_key="secret",
    )
    mock_boto = MagicMock()
    mock_boto.generate_presigned_url.return_value = "https://signed.example/claims/2026/12/1.jpg"
    client._client = mock_boto

    copied = await client.copy_object(
        "car-recognition/2026/12/t1.jpg",
        "claims/2026/12/1.jpg",
        source_bucket="vms-src",
    )
    assert copied == "claims/2026/12/1.jpg"
    mock_boto.copy_object.assert_called_once_with(
        Bucket="vms-prod",
        Key="claims/2026/12/1.jpg",
        CopySource={"Bucket": "vms-src", "Key": "car-recognition/2026/12/t1.jpg"},
    )

    url = client.generate_presigned_url("claims/2026/12/1.jpg", expires_in=600)
    assert url == "https://signed.example/claims/2026/12/1.jpg"
    mock_boto.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={"Bucket": "vms-prod", "Key": "claims/2026/12/1.jpg"},
        ExpiresIn=600,
    )


# --- Orchestrator complaint eligibility in vms_stream ---


async def test_callback_not_found_eligible_photo_publishes_complaint_eligible_true(
    db_session, api_client_overrides
):
    fake_redis, _ = api_client_overrides
    resident = await _seed_resident(db_session, phone="380501110001", telegram_id=910001)
    task = await _seed_task(
        db_session,
        user=resident,
        task_id="cb-elig-1",
        status=CarPhotoRecognitionStatus.PENDING,
        payload={},
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            settings.CAR_RECOGNITION_CALLBACK_PATH,
            headers={"X-Internal-Token": "test-callback-token"},
            json=_eligible_result_payload(task.task_id, plate="KA1111BB"),
        )
    assert resp.status_code == 200
    events = fake_redis.events_for("vms_stream")
    assert len(events) == 1
    assert events[0]["car_search_result"]["found"] is False
    assert events[0]["complaint_eligible"] is True
    assert "complaint_hint" not in events[0]


async def test_callback_not_found_close_photo_publishes_complaint_hint(
    db_session, api_client_overrides
):
    fake_redis, _ = api_client_overrides
    resident = await _seed_resident(db_session, phone="380501110002", telegram_id=910002)
    task = await _seed_task(
        db_session,
        user=resident,
        task_id="cb-close-1",
        status=CarPhotoRecognitionStatus.PENDING,
        payload={},
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            settings.CAR_RECOGNITION_CALLBACK_PATH,
            headers={"X-Internal-Token": "test-callback-token"},
            json=_too_close_result_payload(task.task_id, plate="KA2222BB"),
        )
    assert resp.status_code == 200
    events = fake_redis.events_for("vms_stream")
    assert len(events) == 1
    assert events[0]["complaint_eligible"] is False
    assert "занадто близько" in events[0]["complaint_hint"]


# --- Preview & Create complaints ---


async def test_create_car_complaint_happy_path_copies_s3_and_logs(
    db_session, api_client_overrides
):
    _, fake_s3 = api_client_overrides
    resident = await _seed_resident(db_session, phone="380501110010", telegram_id=910010)
    task = await _seed_task(db_session, user=resident, task_id="cmp-ok-1", plate="AA7777TT")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        prev = await client.post(
            "/api/telegram/car-complaints/preview",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task.task_id},
        )
        assert prev.status_code == 200
        prev_data = prev.json()
        assert prev_data["allowed"] is True
        assert prev_data["plate_number"] == "AA7777TT"
        assert prev_data["already_reported"] is False

        resp = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={
                "telegram_id": resident.telegram_id,
                "task_id": task.task_id,
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["outcome"] == "created"
    assert body["plate_number"] == "AA7777TT"
    assert body["reports_count"] == 1
    assert body["supporter_added"] is False
    assert body["s3_key"].startswith("claims/")
    assert body["s3_key"].endswith(f"/{body['complaint_id']}.jpg")

    assert len(fake_s3.copies) == 1
    assert fake_s3.copies[0] == ("test-vms-bucket", task.s3_key, body["s3_key"])

    saved = (
        await db_session.execute(select(CarComplaint).where(CarComplaint.id == body["complaint_id"]))
    ).scalars().one()
    assert saved.reporter_id == resident.id
    assert saved.recognition_task_id == task.id
    assert saved.phash == "abcdef0123456789"

    activity = (
        await db_session.execute(
            select(UserActivityLog).where(
                UserActivityLog.user_id == resident.id,
                UserActivityLog.action == "car_complaint_created",
            )
        )
    ).scalars().first()
    assert activity is not None


async def test_create_car_complaint_rejects_ineligible_photo_on_server(
    db_session, api_client_overrides
):
    _, fake_s3 = api_client_overrides
    resident = await _seed_resident(db_session, phone="380501110011", telegram_id=910011)
    task = await _seed_task(
        db_session,
        user=resident,
        task_id="cmp-inelig-1",
        plate="AA1212XX",
        payload=_too_close_result_payload("cmp-inelig-1", plate="AA1212XX"),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task.task_id},
        )
    assert resp.status_code == 422
    assert "занадто близько" in resp.json()["detail"]
    assert fake_s3.copies == []


async def test_create_car_complaint_rejects_expired_task_wrong_owner_and_guard(
    db_session, api_client_overrides
):
    owner = await _seed_resident(db_session, phone="380501110012", telegram_id=910012)
    other = await _seed_resident(db_session, phone="380501110013", telegram_id=910013)
    guard = await _seed_resident(
        db_session, phone="380501110014", telegram_id=910014, role=UserRole.GUARD
    )
    old_task = await _seed_task(
        db_session,
        user=owner,
        task_id="cmp-old-1",
        plate="AA3333XX",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=20),
    )
    fresh_task = await _seed_task(
        db_session,
        user=owner,
        task_id="cmp-fresh-1",
        plate="AA4444XX",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_old = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": owner.telegram_id, "task_id": old_task.task_id},
        )
        r_other = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": other.telegram_id, "task_id": fresh_task.task_id},
        )
        r_guard = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": guard.telegram_id, "task_id": fresh_task.task_id},
        )
    assert r_old.status_code == 410
    assert r_other.status_code == 403
    assert r_guard.status_code == 403


async def test_create_car_complaint_rejects_car_in_residents_or_historical_requests(
    db_session, api_client_overrides
):
    resident = await _seed_resident(db_session, phone="380501110015", telegram_id=910015)
    db_session.add(Car(plate_number="AA5555AA", owner_id=resident.id))
    db_session.add(
        GuestRequest(
            user_id=resident.id,
            type=RequestType.GUEST_CAR,
            value="AA6666AA",
            status=RequestStatus.EXPIRED,
        )
    )
    await db_session.commit()

    task_res = await _seed_task(db_session, user=resident, task_id="cmp-res-1", plate="AA5555AA")
    task_exp = await _seed_task(db_session, user=resident, task_id="cmp-exp-1", plate="AA6666AA")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task_res.task_id},
        )
        r2 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task_exp.task_id},
        )
    assert r1.status_code == 409
    assert r2.status_code == 409


async def test_task_cannot_be_used_twice(db_session, api_client_overrides):
    resident = await _seed_resident(db_session, phone="380501110016", telegram_id=910016)
    task = await _seed_task(db_session, user=resident, task_id="cmp-once-1", plate="KA1010TT")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task.task_id},
        )
        r2 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task.task_id},
        )
    assert r1.status_code == 201
    assert r2.status_code == 409


async def test_cooldown_dedup_increments_reports_count_for_other_resident_only(
    db_session, api_client_overrides
):
    _, fake_s3 = api_client_overrides
    res1 = await _seed_resident(db_session, phone="380501110020", telegram_id=910020, full_name="Перший")
    res2 = await _seed_resident(db_session, phone="380501110021", telegram_id=910021, full_name="Другий")

    t1 = await _seed_task(db_session, user=res1, task_id="dup-t1", plate="BB8888CC")
    t1_again = await _seed_task(db_session, user=res1, task_id="dup-t1b", plate="BB8888CC")
    t2 = await _seed_task(db_session, user=res2, task_id="dup-t2", plate="BB8888CC")
    t2_again = await _seed_task(db_session, user=res2, task_id="dup-t2b", plate="BB8888CC")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # First resident creates complaint
        r1 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res1.telegram_id, "task_id": t1.task_id},
        )
        assert r1.status_code == 201
        cid = r1.json()["complaint_id"]
        assert len(fake_s3.copies) == 1

        # Same resident previews another photo of same car -> already_reported_by_me=True
        p1 = await client.post(
            "/api/telegram/car-complaints/preview",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res1.telegram_id, "task_id": t1_again.task_id},
        )
        assert p1.status_code == 200
        assert p1.json()["already_reported"] is True
        assert p1.json()["already_reported_by_me"] is True

        # Same resident submits anyway -> no supporter added, count stays 1
        r1b = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res1.telegram_id, "task_id": t1_again.task_id},
        )
        assert r1b.status_code == 200
        assert r1b.json()["outcome"] == "already_reported"
        assert r1b.json()["supporter_added"] is False
        assert r1b.json()["reports_count"] == 1

        # Second resident previews -> already_reported=True, already_reported_by_me=False
        p2 = await client.post(
            "/api/telegram/car-complaints/preview",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res2.telegram_id, "task_id": t2.task_id},
        )
        assert p2.status_code == 200
        assert p2.json()["already_reported"] is True
        assert p2.json()["already_reported_by_me"] is False

        # Second resident confirms -> supporter_added=True, reports_count=2, NO extra S3 copy
        r2 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={
                "telegram_id": res2.telegram_id,
                "task_id": t2.task_id,
            },
        )
        assert r2.status_code == 200
        assert r2.json()["outcome"] == "already_reported"
        assert r2.json()["complaint_id"] == cid
        assert r2.json()["supporter_added"] is True
        assert r2.json()["reports_count"] == 2
        assert len(fake_s3.copies) == 1

        # Second resident tries again with another photo -> supporter_added=False, count stays 2
        r2b = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res2.telegram_id, "task_id": t2_again.task_id},
        )
        assert r2b.status_code == 200
        assert r2b.json()["supporter_added"] is False
        assert r2b.json()["reports_count"] == 2

    reports = list((await db_session.execute(select(CarComplaintReport))).scalars().all())
    assert len(reports) == 1
    assert reports[0].user_id == res2.id


async def test_cooldown_expired_allows_new_complaint(db_session, api_client_overrides):
    _, fake_s3 = api_client_overrides
    res = await _seed_resident(db_session, phone="380501110025", telegram_id=910025)

    # 24h old complaint is still within 48h cooldown
    recent_complaint = CarComplaint(
        reporter_id=res.id,
        plate_number="CC6666DD",
        s3_bucket="test-vms-bucket",
        s3_key="claims/2026/12/998.jpg",
        reports_count=1,
        created_at=datetime.now(timezone.utc) - timedelta(hours=24),
        last_reported_at=datetime.now(timezone.utc) - timedelta(hours=24),
    )
    # 49h old complaint is past 48h cooldown
    old_complaint = CarComplaint(
        reporter_id=res.id,
        plate_number="CC7777DD",
        s3_bucket="test-vms-bucket",
        s3_key="claims/2026/12/999.jpg",
        reports_count=1,
        created_at=datetime.now(timezone.utc) - timedelta(hours=49),
        last_reported_at=datetime.now(timezone.utc) - timedelta(hours=49),
    )
    db_session.add_all([recent_complaint, old_complaint])
    await db_session.commit()

    task_still_cd = await _seed_task(db_session, user=res, task_id="within-cd-1", plate="CC6666DD")
    task_after_cd = await _seed_task(db_session, user=res, task_id="after-cd-1", plate="CC7777DD")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp_cd = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res.telegram_id, "task_id": task_still_cd.task_id},
        )
        resp = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res.telegram_id, "task_id": task_after_cd.task_id},
        )
    assert resp_cd.status_code == 200
    assert resp_cd.json()["outcome"] == "already_reported"
    assert resp.status_code == 201
    assert resp.json()["outcome"] == "created"
    assert resp.json()["complaint_id"] != old_complaint.id
    assert len(fake_s3.copies) == 1


async def test_hourly_and_daily_rate_limits(db_session, api_client_overrides):
    res = await _seed_resident(db_session, phone="380501110030", telegram_id=910030)

    # Hourly limit: 5 per hour -> 6th fails with 429
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for idx in range(5):
            task = await _seed_task(
                db_session,
                user=res,
                task_id=f"rl-h-{idx}",
                plate=f"AA100{idx}EE",
            )
            r = await client.post(
                "/api/telegram/car-complaints",
                headers={"X-API-Key": "test-api-key"},
                json={"telegram_id": res.telegram_id, "task_id": task.task_id},
            )
            assert r.status_code == 201

        task_6 = await _seed_task(db_session, user=res, task_id="rl-h-6", plate="AA1006EE")
        r_6 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res.telegram_id, "task_id": task_6.task_id},
        )
        assert r_6.status_code == 429
        assert "Retry-After" in r_6.headers
        assert "на годину" in r_6.json()["detail"]

    # Daily limit: 10 per 24h (spaced >1h ago so hourly window is empty) -> 11th fails with 429
    res_day = await _seed_resident(db_session, phone="380501110031", telegram_id=910031)
    now = datetime.now(timezone.utc)
    for idx in range(10):
        ts = now - timedelta(hours=2 + idx)
        db_session.add(
            CarComplaint(
                reporter_id=res_day.id,
                plate_number=f"KA20{idx:02d}EE",
                s3_bucket="test-vms-bucket",
                s3_key=f"claims/2026/12/5{idx:02d}.jpg",
                created_at=ts,
                last_reported_at=ts,
            )
        )
    await db_session.commit()

    task_day_11 = await _seed_task(db_session, user=res_day, task_id="rl-d-11", plate="KA2099EE")
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_day = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": res_day.telegram_id, "task_id": task_day_11.task_id},
        )
    assert r_day.status_code == 429
    assert "Retry-After" in r_day.headers
    assert "на добу" in r_day.json()["detail"]


async def test_s3_copy_failure_rolls_back_db_row(db_session, api_client_overrides):
    _, fake_s3 = api_client_overrides
    fake_s3.copy_error = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "Not Found"}},
        "CopyObject",
    )
    resident = await _seed_resident(db_session, phone="380501110040", telegram_id=910040)
    task = await _seed_task(db_session, user=resident, task_id="s3-err-1", plate="EE9090FF")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": resident.telegram_id, "task_id": task.task_id},
        )
    assert resp.status_code == 410

    rows = list((await db_session.execute(select(CarComplaint))).scalars().all())
    assert rows == []


# --- SQLAdmin view & formatters ---


def test_car_complaint_admin_config_and_formatters(monkeypatch):
    admin_view = CarComplaintAdmin()
    assert admin_view.column_default_sort == ("created_at", True)
    assert admin_view.can_create is False
    assert admin_view.can_delete is False
    assert admin_view.can_edit is True
    assert admin_view.form_columns == [CarComplaint.admin_note]

    req_admin = MagicMock(session={"user": {"is_admin": True, "is_superadmin": False}})
    req_super = MagicMock(session={"user": {"is_admin": False, "is_superadmin": True}})
    req_regular = MagicMock(session={"user": {"is_admin": False, "is_superadmin": False}})
    assert admin_view.is_accessible(req_admin) is True
    assert admin_view.is_accessible(req_super) is True
    assert admin_view.is_accessible(req_regular) is False

    fake_s3 = ComplaintFakeS3Client()
    monkeypatch.setattr("src.admin.car_complaint_admin.get_s3_client", lambda: fake_s3)

    complaint = CarComplaint(
        id=7,
        plate_number="AA1234BB",
        s3_bucket="vms-prod",
        s3_key="claims/2026/12/7.jpg",
    )
    thumb = str(format_complaint_photo(complaint, full=False))
    full = str(format_complaint_photo(complaint, full=True))
    assert "https://s3.example/vms-prod/claims/2026/12/7.jpg" in thumb
    assert "<img " in thumb
    assert "Відкрити фото у новій вкладці" in full

    # Fallback when S3 is unconfigured
    bad_s3 = MagicMock()
    bad_s3.generate_presigned_url.side_effect = RuntimeError("S3 storage is not configured")
    monkeypatch.setattr("src.admin.car_complaint_admin.get_s3_client", lambda: bad_s3)
    assert format_complaint_photo(complaint, full=False) == "claims/2026/12/7.jpg"

    # Resident & supporter formatting with XSS escaping
    user = MagicMock(
        id=1,
        full_name="<b>Тест</b>",
        phone_number="380501234567",
        apartment=MagicMock(number="12", building=MagicMock(address="вул. Тест, 1")),
    )
    assert "<b>Тест</b> (380501234567) — вул. Тест, 1, кв. 12" == format_resident_info(user)

    rep = MagicMock(
        created_at=datetime(2026, 12, 7, 12, 30, tzinfo=timezone.utc),
        user=user,
    )
    complaint_with_reports = MagicMock(reports=[rep])
    rendered_reports = str(format_complaint_reports(complaint_with_reports))
    assert "&lt;b&gt;Тест&lt;/b&gt;" in rendered_reports
    assert "<b>Тест</b>" not in rendered_reports


# --- Complaint notification recipients & SettingsView helpers ---


async def test_complaint_recipient_candidates_and_filtering(db_session):
    regular = await _seed_resident(db_session, phone="380501110050", telegram_id=910050)
    guard = await _seed_resident(
        db_session, phone="380501110051", telegram_id=910051, role=UserRole.GUARD, full_name="Охоронець 1"
    )
    res_admin = await _seed_resident(
        db_session, phone="380501110052", telegram_id=910052, full_name="Адмін-мешканець"
    )
    res_admin.is_admin = True
    deleted_guard = await _seed_resident(
        db_session,
        phone="380501110053",
        telegram_id=910053,
        role=UserRole.GUARD,
        is_deleted=True,
    )
    await db_session.commit()

    candidates = await get_complaint_recipient_candidates(db_session)
    candidate_ids = {u.id for u in candidates}
    assert guard.id in candidate_ids
    assert res_admin.id in candidate_ids
    assert regular.id not in candidate_ids
    assert deleted_guard.id not in candidate_ids

    filtered = filter_valid_recipient_ids(
        [str(guard.id), str(regular.id), str(res_admin.id), str(guard.id), "bad", "999999"],
        candidates,
    )
    assert filtered == [guard.id, res_admin.id]


async def test_new_complaint_notifies_configured_recipients_but_supporter_does_not(
    db_session, api_client_overrides
):
    fake_redis, _ = api_client_overrides
    reporter = await _seed_resident(
        db_session, phone="380501110060", telegram_id=910060, full_name="Олег Мешканець"
    )
    supporter = await _seed_resident(
        db_session, phone="380501110061", telegram_id=910061, full_name="Інший Мешканець"
    )
    guard_with_tg = await _seed_resident(
        db_session, phone="380501110062", telegram_id=910062, role=UserRole.GUARD
    )
    admin_with_tg = await _seed_resident(
        db_session, phone="380501110063", telegram_id=910063
    )
    admin_with_tg.is_admin = True

    guard_no_tg = User(phone_number="380501110064", role=UserRole.GUARD, full_name="Без TG")
    db_session.add(guard_no_tg)
    await db_session.flush()

    deleted_admin = await _seed_resident(
        db_session, phone="380501110065", telegram_id=910065, is_deleted=True
    )
    deleted_admin.is_admin = True

    # Configure mix of eligible + ineligible IDs in SystemSettings
    db_session.add(
        SystemSettings(
            id=1,
            guest_parking_spots=11,
            guest_parking_spots_offset=0,
            complaint_recipient_ids=[
                guard_with_tg.id,
                admin_with_tg.id,
                guard_no_tg.id,
                deleted_admin.id,
                supporter.id,  # regular resident must still be filtered out at send time
            ],
        )
    )
    await db_session.commit()

    t1 = await _seed_task(db_session, user=reporter, task_id="notif-t1", plate="KA9090BB")
    t2 = await _seed_task(db_session, user=supporter, task_id="notif-t2", plate="KA9090BB")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": reporter.telegram_id, "task_id": t1.task_id},
        )
        assert r1.status_code == 201

        r2 = await client.post(
            "/api/telegram/car-complaints",
            headers={"X-API-Key": "test-api-key"},
            json={"telegram_id": supporter.telegram_id, "task_id": t2.task_id},
        )
        assert r2.status_code == 200
        assert r2.json()["supporter_added"] is True

    events = fake_redis.events_for("vms_stream")
    complaint_events = [e for e in events if e.get("event") == "new_car_complaint"]
    assert len(complaint_events) == 1
    ev = complaint_events[0]
    assert ev["complaint_id"] == r1.json()["complaint_id"]
    assert ev["plate_number"] == "KA9090BB"
    assert ev["reporter_name"] == "Олег Мешканець"
    assert ev["reporter_phone"] == "380501110060"
    assert "вул. Замковецька, 102" in ev["reporter_address"]
    assert ev["photo_url"].startswith("https://s3.example/test-vms-bucket/claims/")
    assert set(ev["recipient_telegram_ids"]) == {910062, 910063}
