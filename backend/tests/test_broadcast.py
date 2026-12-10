from contextlib import asynccontextmanager
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from src.admin import broadcast_create_admin
from src.database import get_db, get_redis
from src.main import app
from src.models.broadcast import BroadcastDelivery, BroadcastMessage, BroadcastStatus
from src.models.user import User, UserRole
from src.models.user_activity_log import UserActivityLog
from src.security import get_password_hash
from src.services.broadcast import (
    MAX_BROADCAST_TEXT_LENGTH,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    resolve_admin_broadcast_recipients,
    validate_telegram_broadcast_text,
)


class FakeRedis:
    def __init__(self, *, fail_xadd: bool = False) -> None:
        self.streams: list[tuple[str, dict]] = []
        self.fail_xadd = fail_xadd

    async def xadd(self, stream_name: str, fields: dict) -> str:
        if self.fail_xadd:
            raise RuntimeError("Redis connection failed")
        self.streams.append((stream_name, fields))
        return f"{len(self.streams)}-0"

    def events_for(self, stream_name: str) -> list[dict]:
        return [
            json.loads(fields["payload"])
            for name, fields in self.streams
            if name == stream_name
        ]


async def _create_user(
    session,
    *,
    phone_number: str,
    telegram_id: int | None,
    full_name: str | None = None,
    role: UserRole = UserRole.RESIDENT,
    is_admin: bool = False,
    is_superadmin: bool = False,
    is_deleted: bool = False,
) -> User:
    user = User(
        phone_number=phone_number,
        role=role,
        full_name=full_name or f"User {phone_number}",
        is_admin=is_admin,
        is_superadmin=is_superadmin,
        is_deleted=is_deleted,
    )
    session.add(user)
    await session.flush()
    if telegram_id is not None:
        # User.before_insert resets telegram_id to None; set it after initial insert.
        user.telegram_id = telegram_id
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
async def api_client_env(db_session, monkeypatch):
    api_key = "test-broadcast-api-key"
    monkeypatch.setenv("API_KEY", api_key)
    fake_redis = FakeRedis()

    async def override_get_db():
        yield db_session

    async def override_get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"X-API-Key": api_key},
    ) as client:
        try:
            yield client, fake_redis
        finally:
            app.dependency_overrides.clear()


async def test_preview_rejects_unauthorized_users(db_session, api_client_env):
    client, _ = api_client_env

    await _create_user(db_session, phone_number="380991111111", telegram_id=101, role=UserRole.RESIDENT)
    await _create_user(db_session, phone_number="380991111112", telegram_id=102, role=UserRole.RESIDENT, is_admin=True)
    await _create_user(db_session, phone_number="380991111113", telegram_id=103, role=UserRole.GUARD, is_admin=False)
    await _create_user(
        db_session,
        phone_number="380991111114",
        telegram_id=104,
        role=UserRole.GUARD,
        is_admin=True,
        is_deleted=True,
    )

    for tg_id in (101, 102, 103, 104, 999999):
        resp = await client.post("/api/telegram/broadcast/preview", json={"telegram_id": tg_id})
        assert resp.status_code == 403, f"Expected 403 for telegram_id={tg_id}, got {resp.status_code}"


async def test_preview_allows_guard_admin_and_superadmin_and_counts_recipients(db_session, api_client_env):
    client, _ = api_client_env

    await _create_user(
        db_session,
        phone_number="380992222201",
        telegram_id=201,
        role=UserRole.RESIDENT,
    )
    await _create_user(
        db_session,
        phone_number="380992222202",
        telegram_id=None,
        role=UserRole.RESIDENT,
    )
    await _create_user(
        db_session,
        phone_number="380992222203",
        telegram_id=203,
        role=UserRole.RESIDENT,
        is_deleted=True,
    )
    await _create_user(
        db_session,
        phone_number="380992222204",
        telegram_id=204,
        role=UserRole.GUARD,
        is_admin=False,
    )
    await _create_user(
        db_session,
        phone_number="380992222205",
        telegram_id=205,
        role=UserRole.GUARD,
        is_admin=True,
    )
    await _create_user(
        db_session,
        phone_number="380992222206",
        telegram_id=206,
        role=UserRole.RESIDENT,
        is_superadmin=True,
    )

    resp_guard_admin = await client.post("/api/telegram/broadcast/preview", json={"telegram_id": 205})
    assert resp_guard_admin.status_code == 200
    assert resp_guard_admin.json() == {
        "allowed": True,
        "recipients_count": 4,
        "is_admin": True,
        "is_superadmin": False,
    }

    resp_superadmin = await client.post("/api/telegram/broadcast/preview", json={"telegram_id": 206})
    assert resp_superadmin.status_code == 200
    assert resp_superadmin.json() == {
        "allowed": True,
        "recipients_count": 4,
        "is_admin": False,
        "is_superadmin": True,
    }


async def test_create_broadcast_persists_enqueues_stream_and_logs_activity(db_session, api_client_env):
    client, fake_redis = api_client_env

    await _create_user(
        db_session,
        phone_number="380993333301",
        telegram_id=301,
        role=UserRole.RESIDENT,
    )
    await _create_user(
        db_session,
        phone_number="380993333302",
        telegram_id=None,
        role=UserRole.RESIDENT,
    )
    await _create_user(
        db_session,
        phone_number="380993333303",
        telegram_id=303,
        role=UserRole.RESIDENT,
        is_deleted=True,
    )
    await _create_user(
        db_session,
        phone_number="380993333304",
        telegram_id=304,
        role=UserRole.GUARD,
        is_admin=False,
    )
    guard_admin = await _create_user(
        db_session,
        phone_number="380993333305",
        telegram_id=305,
        role=UserRole.GUARD,
        is_admin=True,
    )

    resp = await client.post(
        "/api/telegram/broadcast",
        json={
            "telegram_id": 305,
            "text": "  КПП №2 працює у штатному режимі.  ",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "pending"
    assert body["total_recipients"] == 3

    broadcast = await db_session.get(BroadcastMessage, body["id"])
    assert broadcast is not None
    assert broadcast.sender_id == guard_admin.id
    assert broadcast.text == "КПП №2 працює у штатному режимі."
    assert broadcast.status == BroadcastStatus.PENDING
    assert broadcast.total_recipients == 3
    assert broadcast.sent_count == 0
    assert broadcast.failed_count == 0
    assert broadcast.completed_at is None

    events = fake_redis.events_for("vms_stream")
    assert len(events) == 1
    assert events[0] == {
        "event": "guard_broadcast",
        "broadcast_id": broadcast.id,
        "sender_telegram_id": 305,
        "text": "КПП №2 працює у штатному режимі.",
        "recipient_telegram_ids": [301, 304, 305],
    }

    log_stmt = select(UserActivityLog).where(
        UserActivityLog.user_id == guard_admin.id,
        UserActivityLog.action == "broadcast_created",
    )
    log_record = (await db_session.execute(log_stmt)).scalars().first()
    assert log_record is not None
    assert log_record.details == {"broadcast_id": broadcast.id, "total_recipients": 3}


async def test_create_broadcast_validation_errors(db_session, api_client_env):
    client, _ = api_client_env

    await _create_user(db_session, phone_number="380994444401", telegram_id=401, role=UserRole.GUARD, is_admin=True)

    resp_blank = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 401, "text": "   \n  "},
    )
    assert resp_blank.status_code == 400

    resp_long = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 401, "text": "a" * (MAX_BROADCAST_TEXT_LENGTH + 1)},
    )
    assert resp_long.status_code == 400


async def test_create_broadcast_marks_failed_on_redis_error(db_session, api_client_env):
    client, fake_redis = api_client_env
    fake_redis.fail_xadd = True

    await _create_user(db_session, phone_number="380995555501", telegram_id=501, role=UserRole.GUARD, is_admin=True)

    resp = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 501, "text": "Тестове оголошення"},
    )
    assert resp.status_code == 503

    broadcast = (await db_session.execute(select(BroadcastMessage))).scalars().first()
    assert broadcast is not None
    assert broadcast.status == BroadcastStatus.FAILED
    assert broadcast.completed_at is not None


async def test_update_broadcast_status_updates_counters_and_completed_at(db_session, api_client_env):
    client, _ = api_client_env

    await _create_user(db_session, phone_number="380996666601", telegram_id=601, role=UserRole.GUARD, is_admin=True)
    create_resp = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 601, "text": "Оновлення статусу"},
    )
    broadcast_id = create_resp.json()["id"]

    in_progress_resp = await client.patch(
        f"/api/telegram/broadcast/{broadcast_id}/status",
        json={"status": "in_progress", "sent_count": 0, "failed_count": 0},
    )
    assert in_progress_resp.status_code == 200
    assert in_progress_resp.json()["status"] == "in_progress"
    assert in_progress_resp.json()["completed_at"] is None

    completed_resp = await client.patch(
        f"/api/telegram/broadcast/{broadcast_id}/status",
        json={"status": "completed", "sent_count": 1, "failed_count": 0},
    )
    assert completed_resp.status_code == 200
    data = completed_resp.json()
    assert data["status"] == "completed"
    assert data["sent_count"] == 1
    assert data["failed_count"] == 0
    assert data["completed_at"] is not None

    not_found_resp = await client.patch(
        "/api/telegram/broadcast/999999/status",
        json={"status": "completed", "sent_count": 0, "failed_count": 0},
    )
    assert not_found_resp.status_code == 404


async def test_delete_broadcast_flow_allows_any_guard_admin_and_updates_deliveries(db_session, api_client_env):
    client, fake_redis = api_client_env

    await _create_user(db_session, phone_number="380997777701", telegram_id=701, role=UserRole.RESIDENT)
    await _create_user(db_session, phone_number="380997777702", telegram_id=702, role=UserRole.GUARD, is_admin=False)
    await _create_user(db_session, phone_number="380997777703", telegram_id=703, role=UserRole.GUARD, is_admin=True)
    other_guard_admin = await _create_user(
        db_session,
        phone_number="380997777704",
        telegram_id=704,
        role=UserRole.GUARD,
        is_admin=True,
    )

    create_resp = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 703, "text": "Тимчасове обмеження"},
    )
    broadcast_id = create_resp.json()["id"]

    # Pending broadcast cannot be deleted yet
    pending_del = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 704},
    )
    assert pending_del.status_code == 409

    # Persist deliveries idempotently
    deliveries_payload = [
        {"recipient_telegram_id": 701, "message_id": 1001},
        {"recipient_telegram_id": 702, "message_id": 1002},
        {"recipient_telegram_id": 703, "message_id": 1003},
    ]
    for _ in range(2):
        status_resp = await client.patch(
            f"/api/telegram/broadcast/{broadcast_id}/status",
            json={
                "status": "completed",
                "sent_count": 3,
                "failed_count": 1,
                "deliveries": deliveries_payload,
            },
        )
        assert status_resp.status_code == 200

    saved_deliveries = list(
        (
            await db_session.execute(
                select(BroadcastDelivery).where(BroadcastDelivery.broadcast_id == broadcast_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(saved_deliveries) == 3

    # Non-admins cannot delete
    for tg_id in (701, 702):
        forbidden = await client.post(
            f"/api/telegram/broadcast/{broadcast_id}/delete",
            json={"telegram_id": tg_id},
        )
        assert forbidden.status_code == 403

    # Another guard admin can initiate deletion
    del_resp = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 704},
    )
    assert del_resp.status_code == 202
    assert del_resp.json() == {
        "id": broadcast_id,
        "status": "deleting",
        "total_to_delete": 3,
    }

    # Duplicate delete request while deleting is rejected
    dup_resp = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 703},
    )
    assert dup_resp.status_code == 409

    events = fake_redis.events_for("vms_stream")
    delete_events = [ev for ev in events if ev["event"] == "guard_broadcast_delete"]
    assert len(delete_events) == 1
    assert delete_events[0] == {
        "event": "guard_broadcast_delete",
        "broadcast_id": broadcast_id,
        "requester_telegram_id": 704,
        "deliveries": [
            {"chat_id": 701, "message_id": 1001},
            {"chat_id": 702, "message_id": 1002},
            {"chat_id": 703, "message_id": 1003},
        ],
    }

    # Bot reports deletion completion
    done_resp = await client.patch(
        f"/api/telegram/broadcast/{broadcast_id}/delete-status",
        json={
            "deleted_count": 2,
            "delete_failed_count": 1,
            "deleted_recipient_ids": [701, 702],
        },
    )
    assert done_resp.status_code == 200
    assert done_resp.json()["deleted_count"] == 2
    assert done_resp.json()["delete_failed_count"] == 1
    assert done_resp.json()["deleted_at"] is not None

    db_session.expire_all()
    broadcast = await db_session.get(BroadcastMessage, broadcast_id)
    assert broadcast.deleted_by == other_guard_admin.id
    assert broadcast.deleted_at is not None

    updated_deliveries = {
        row.recipient_telegram_id: row.deleted_at
        for row in (
            await db_session.execute(
                select(BroadcastDelivery).where(BroadcastDelivery.broadcast_id == broadcast_id)
            )
        )
        .scalars()
        .all()
    }
    assert updated_deliveries[701] is not None
    assert updated_deliveries[702] is not None
    assert updated_deliveries[703] is None

    # Already deleted broadcast returns 409
    already_deleted = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 703},
    )
    assert already_deleted.status_code == 409


async def test_delete_broadcast_rejects_expired_48h_and_rolls_back_on_redis_error(db_session, api_client_env):
    client, fake_redis = api_client_env

    await _create_user(db_session, phone_number="380998888801", telegram_id=801, role=UserRole.GUARD, is_admin=True)
    create_resp = await client.post(
        "/api/telegram/broadcast",
        json={"telegram_id": 801, "text": "Старе повідомлення"},
    )
    broadcast_id = create_resp.json()["id"]

    await client.patch(
        f"/api/telegram/broadcast/{broadcast_id}/status",
        json={
            "status": "completed",
            "sent_count": 1,
            "failed_count": 0,
            "deliveries": [{"recipient_telegram_id": 801, "message_id": 2001}],
        },
    )

    # Redis error rolls back delete_requested_at so retry is possible
    fake_redis.fail_xadd = True
    err_resp = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 801},
    )
    assert err_resp.status_code == 503

    db_session.expire_all()
    broadcast = await db_session.get(BroadcastMessage, broadcast_id)
    assert broadcast.delete_requested_at is None
    assert broadcast.deleted_by is None

    # Older than 48h returns 400
    fake_redis.fail_xadd = False
    broadcast.created_at = datetime.now(timezone.utc) - timedelta(hours=49)
    await db_session.commit()

    expired_resp = await client.post(
        f"/api/telegram/broadcast/{broadcast_id}/delete",
        json={"telegram_id": 801},
    )
    assert expired_resp.status_code == 400
    assert "48" in expired_resp.json()["detail"]


def test_validate_telegram_broadcast_text_plain_mode():
    ok = validate_telegram_broadcast_text("Привіт!\r\nНовий рядок <без тегів> & ок", parse_mode="plain")
    assert ok.is_valid is True
    assert ok.errors == []
    assert ok.normalized_text == "Привіт!\nНовий рядок <без тегів> & ок"
    assert ok.parse_mode == "plain"

    empty = validate_telegram_broadcast_text("   \r\n  ", parse_mode="plain")
    assert empty.is_valid is False
    assert empty.errors

    # Supplementary emoji counts as 2 UTF-16 code units in Telegram
    at_limit = validate_telegram_broadcast_text("🚗" * 2048, parse_mode="plain")
    assert at_limit.is_valid is True
    assert at_limit.utf16_length == TELEGRAM_MAX_MESSAGE_LENGTH

    over_limit = validate_telegram_broadcast_text("🚗" * 2049, parse_mode="plain")
    assert over_limit.is_valid is False
    assert over_limit.utf16_length == TELEGRAM_MAX_MESSAGE_LENGTH + 2


def test_validate_telegram_broadcast_text_html_mode():
    valid = validate_telegram_broadcast_text(
        '<b>Увага!</b>\n<i>Перевірка</i> &amp; <a href="https://example.com">сайт</a>\n'
        '<span class="tg-spoiler">секрет</span> <code>AA1234BB</code>',
        parse_mode="html",
    )
    assert valid.is_valid is True
    assert valid.errors == []
    assert valid.parse_mode == "html"
    assert valid.utf16_length < len(valid.normalized_text)

    bad_cases = [
        "<b>Незакритий тег",
        "<b><i>Переплутані</b></i>",
        "Зайвий</b>",
        "Перенос<br>рядка",
        "<script>alert(1)</script>",
        "Неекранований < символ",
        "Неекранований & амперсанд",
        '<a href="javascript:alert(1)">посилання</a>',
        '<b onclick="alert(1)">тест</b>',
        "<code><b>вкладений</b></code>",
        "<span>без спойлера</span>",
        "<b>   </b>",
    ]
    for sample in bad_cases:
        res = validate_telegram_broadcast_text(sample, parse_mode="html")
        assert res.is_valid is False, f"Expected invalid HTML for: {sample!r}"
        assert res.errors


async def test_resolve_admin_broadcast_recipients_all_groups_and_selected(db_session):
    resident = await _create_user(
        db_session, phone_number="380999100001", telegram_id=9101, role=UserRole.RESIDENT
    )
    resident_admin = await _create_user(
        db_session, phone_number="380999100002", telegram_id=9102, role=UserRole.RESIDENT, is_admin=True
    )
    guard = await _create_user(
        db_session, phone_number="380999100003", telegram_id=9103, role=UserRole.GUARD
    )
    superadmin = await _create_user(
        db_session,
        phone_number="380999100004",
        telegram_id=9104,
        role=UserRole.GUARD,
        is_admin=True,
        is_superadmin=True,
    )
    no_tg = await _create_user(
        db_session, phone_number="380999100005", telegram_id=None, role=UserRole.RESIDENT
    )
    deleted = await _create_user(
        db_session, phone_number="380999100006", telegram_id=9106, role=UserRole.RESIDENT, is_deleted=True
    )

    assert await resolve_admin_broadcast_recipients(db_session, audience_mode="all") == [
        9101,
        9102,
        9103,
        9104,
    ]
    assert await resolve_admin_broadcast_recipients(
        db_session, audience_mode="groups", selected_groups=["residents"]
    ) == [9101, 9102]
    assert await resolve_admin_broadcast_recipients(
        db_session, audience_mode="groups", selected_groups=["guards"]
    ) == [9103, 9104]
    assert await resolve_admin_broadcast_recipients(
        db_session, audience_mode="groups", selected_groups=["admins"]
    ) == [9102, 9104]
    # Union of residents + admins deduplicates resident_admin (9102)
    assert await resolve_admin_broadcast_recipients(
        db_session, audience_mode="groups", selected_groups=["residents", "admins"]
    ) == [9101, 9102, 9104]
    assert await resolve_admin_broadcast_recipients(
        db_session, audience_mode="groups", selected_groups=[]
    ) == []
    # Partial selection filters out no-telegram and deleted users
    assert await resolve_admin_broadcast_recipients(
        db_session,
        audience_mode="selected",
        selected_user_ids=[resident.id, guard.id, no_tg.id, deleted.id, superadmin.id],
    ) == [9101, 9103, 9104]
    assert resident_admin.id > 0


async def _create_panel_user(
    session,
    *,
    username: str,
    password: str,
    phone_number: str,
    telegram_id: int | None,
    role: UserRole = UserRole.GUARD,
    is_admin: bool = True,
    is_superadmin: bool = False,
) -> User:
    user = User(
        username=username,
        hashed_password=get_password_hash(password),
        phone_number=phone_number,
        role=role,
        full_name=username,
        is_admin=is_admin,
        is_superadmin=is_superadmin,
        is_deleted=False,
    )
    session.add(user)
    await session.flush()
    if telegram_id is not None:
        user.telegram_id = telegram_id
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
async def admin_broadcast_env(db_session, monkeypatch):
    fake_redis = FakeRedis()

    @asynccontextmanager
    async def fake_session_local():
        yield db_session

    async def fake_get_redis():
        return fake_redis

    monkeypatch.setattr(broadcast_create_admin, "AsyncSessionLocal", fake_session_local)
    monkeypatch.setattr(broadcast_create_admin, "get_redis", fake_get_redis)
    monkeypatch.setattr("src.security.AsyncSessionLocal", fake_session_local)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        yield client, fake_redis


async def test_admin_broadcast_view_requires_superadmin(db_session, admin_broadcast_env):
    client, _ = admin_broadcast_env

    await _create_panel_user(
        db_session,
        username="regular_admin",
        password="secret",
        phone_number="380999200001",
        telegram_id=9201,
        is_admin=True,
        is_superadmin=False,
    )

    # Unauthenticated access redirected / forbidden
    anon_get = await client.get("/admin/broadcast-create")
    assert anon_get.status_code == 302
    assert "/admin/login" in anon_get.headers["location"]

    anon_val = await client.post("/admin/broadcast-create/validate", json={"text": "test"})
    assert anon_val.status_code == 302
    assert "/admin/login" in anon_val.headers["location"]

    # Regular admin (not superadmin) also denied
    login_resp = await client.post(
        "/admin/login",
        data={"username": "regular_admin", "password": "secret"},
    )
    assert login_resp.status_code == 302

    admin_get = await client.get("/admin/broadcast-create")
    assert admin_get.status_code == 403

    admin_val = await client.post("/admin/broadcast-create/validate", json={"text": "test"})
    assert admin_val.status_code == 403


async def test_admin_broadcast_view_validate_and_send(db_session, admin_broadcast_env):
    client, fake_redis = admin_broadcast_env

    sadmin = await _create_panel_user(
        db_session,
        username="sadmin_test",
        password="secret",
        phone_number="380999300001",
        telegram_id=9301,
        is_admin=True,
        is_superadmin=True,
    )
    resident = await _create_user(
        db_session, phone_number="380999300002", telegram_id=9302, role=UserRole.RESIDENT
    )
    guard = await _create_user(
        db_session, phone_number="380999300003", telegram_id=9303, role=UserRole.GUARD
    )

    login_resp = await client.post(
        "/admin/login",
        data={"username": "sadmin_test", "password": "secret"},
    )
    assert login_resp.status_code == 302

    # GET page renders for superadmin
    page = await client.get("/admin/broadcast-create")
    assert page.status_code == 200
    assert "Створити розсилку" in page.text

    # AJAX validate catches bad HTML
    bad_val = await client.post(
        "/admin/broadcast-create/validate",
        json={
            "text": "<b>Зламаний HTML",
            "parse_mode": "html",
            "audience_mode": "all",
        },
    )
    assert bad_val.status_code == 200
    bad_payload = bad_val.json()
    assert bad_payload["is_valid"] is False
    assert bad_payload["errors"]

    # AJAX validate passes for valid plain text + group selection
    ok_val = await client.post(
        "/admin/broadcast-create/validate",
        json={
            "text": "Тестове повідомлення для мешканців",
            "parse_mode": "plain",
            "audience_mode": "groups",
            "groups": ["residents"],
        },
    )
    assert ok_val.status_code == 200
    ok_payload = ok_val.json()
    assert ok_payload["is_valid"] is True
    assert ok_payload["recipient_count"] == 1

    # POST send to partially selected users in plain mode (no guard prefix)
    send_resp = await client.post(
        "/admin/broadcast-create",
        data={
            "action": "send",
            "text": "Привіт, сусіди!\r\nНові функції бота.",
            "parse_mode": "plain",
            "audience_mode": "selected",
            "selected_user_ids": [str(resident.id), str(guard.id)],
        },
    )
    assert send_resp.status_code == 303
    assert "sent_id=" in send_resp.headers["location"]
    assert "recipients=2" in send_resp.headers["location"]

    events = fake_redis.events_for("vms_stream")
    assert len(events) == 1
    event = events[0]
    assert event["event"] == "guard_broadcast"
    assert event["include_guard_prefix"] is False
    assert event["parse_mode"] == "plain"
    assert event["text"] == "Привіт, сусіди!\nНові функції бота."
    assert event["recipient_telegram_ids"] == [9302, 9303]
    assert event["sender_telegram_id"] == 9301

    broadcast = await db_session.get(BroadcastMessage, event["broadcast_id"])
    assert broadcast is not None
    assert broadcast.sender_id == sadmin.id
    assert broadcast.total_recipients == 2
    assert broadcast.status == BroadcastStatus.PENDING

    # POST send in HTML mode to admins group
    html_send = await client.post(
        "/admin/broadcast-create",
        data={
            "action": "send",
            "text": "<b>Новина</b>\nВсе працює!",
            "parse_mode": "html",
            "audience_mode": "groups",
            "groups": ["admins"],
        },
    )
    assert html_send.status_code == 303
    events = fake_redis.events_for("vms_stream")
    assert len(events) == 2
    assert events[1]["include_guard_prefix"] is False
    assert events[1]["parse_mode"] == "html"
    assert events[1]["recipient_telegram_ids"] == [9301]
