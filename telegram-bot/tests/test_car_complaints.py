import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("LIVING_COMPLEX_NAME", "TestComplex")
os.environ.setdefault("GUARD_DASHBOARD_URL", "http://localhost")

import pytest
from aiogram import Dispatcher
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendPhoto
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from src.handlers import car_complaint, notify
from src.keyboards import (
    CarComplaintActionCB,
    CarComplaintStartCB,
    kb_main,
)
from src.services.stream_listener import handle_event
from src.states import CarComplaintState


def _make_mock_bot():
    bot = MagicMock()
    bot.id = 999
    bot.send_message = AsyncMock()
    bot.send_photo = AsyncMock()
    bot.edit_message_text = AsyncMock()
    bot.edit_message_reply_markup = AsyncMock()

    sent_messages = []

    async def fake_bot_call(method, request_timeout=None):
        sent_messages.append(method)
        if method.__class__.__name__ == "AnswerCallbackQuery":
            return True
        if method.__class__.__name__ == "EditMessageReplyMarkup":
            return True
        return Message(
            message_id=500 + len(sent_messages),
            date=datetime.now(timezone.utc),
            chat=Chat(id=getattr(method, "chat_id", 100), type="private"),
            text=getattr(method, "text", ""),
        ).as_(bot)

    bot.side_effect = fake_bot_call
    bot.sent_methods = sent_messages
    return bot


def _make_callback_update(
    *,
    user_id: int,
    chat_id: int,
    data: str,
    update_id: int = 1,
) -> Update:
    msg = Message(
        message_id=100 + update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private"),
        text="source message",
    )
    cb = CallbackQuery(
        id=f"cb-{update_id}",
        from_user=User(id=user_id, is_bot=False, first_name="Resident"),
        chat_instance="inst-1",
        message=msg,
        data=data,
    )
    return Update(update_id=update_id, callback_query=cb)


def _make_text_update(
    *,
    user_id: int,
    chat_id: int,
    text: str,
    update_id: int = 2,
) -> Update:
    msg = Message(
        message_id=200 + update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Resident"),
        text=text,
    )
    return Update(update_id=update_id, message=msg)


def _json_response(status_code: int, payload: dict) -> MagicMock:
    resp = MagicMock(status_code=status_code)
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


@pytest.fixture
def complaint_bot_env():
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)
    car_complaint.router._parent_router = None
    dp.include_router(car_complaint.router)
    try:
        yield dp, storage
    finally:
        car_complaint.router._parent_router = None


# --- Recognition card rendering with complaint button / hint ---


async def test_not_found_eligible_renders_complaint_button(monkeypatch):
    bot = _make_mock_bot()
    storage = MemoryStorage()
    scheduled_coros = []

    def fake_create_task(coro):
        scheduled_coros.append(coro)
        coro.close()
        return MagicMock()

    monkeypatch.setattr(notify.asyncio, "create_task", fake_create_task)

    event = {
        "event": "car_photo_recognition_result",
        "task_id": "550e8400-e29b-41d4-a716-446655440000",
        "chat_id": 101,
        "status_message_id": 500,
        "outcome": "recognized",
        "complaint_eligible": True,
        "requester": {"telegram_id": 101, "role": "resident", "is_admin": False, "is_superadmin": False},
        "car_search_result": {
            "plate": "AA9999ZZ",
            "found": False,
            "type": None,
            "multiple": False,
            "info": {},
        },
    }

    await handle_event(bot, event, storage)

    bot.edit_message_text.assert_awaited_once()
    kwargs = bot.edit_message_text.call_args.kwargs
    assert "AA9999ZZ" in kwargs["text"]
    assert "НЕ знайдено" in kwargs["text"]
    assert kwargs["reply_markup"] is not None
    btn = kwargs["reply_markup"].inline_keyboard[0][0]
    assert "Повідомити охорону" in btn.text
    assert btn.callback_data == CarComplaintStartCB(task_id="550e8400-e29b-41d4-a716-446655440000").pack()
    assert len(scheduled_coros) == 1


async def test_not_found_ineligible_appends_hint_without_button():
    bot = _make_mock_bot()
    storage = MemoryStorage()

    hint = "📷 Фото зроблено занадто близько — зробіть фото здалеку."
    event = {
        "event": "car_photo_recognition_result",
        "task_id": "task-close-1",
        "chat_id": 102,
        "status_message_id": 501,
        "outcome": "recognized",
        "complaint_eligible": False,
        "complaint_hint": hint,
        "requester": {"telegram_id": 102, "role": "resident", "is_admin": False, "is_superadmin": False},
        "car_search_result": {
            "plate": "AA9999ZZ",
            "found": False,
            "type": None,
            "multiple": False,
            "info": {},
        },
    }

    await handle_event(bot, event, storage)

    bot.edit_message_text.assert_awaited_once()
    kwargs = bot.edit_message_text.call_args.kwargs
    assert hint in kwargs["text"]
    assert kwargs["reply_markup"] is None


# --- Direct confirmation complaint flows ---


async def test_complaint_flow_direct_confirmation_and_create(complaint_bot_env, monkeypatch):
    dp, storage = complaint_bot_env
    bot = _make_mock_bot()
    key = StorageKey(bot_id=bot.id, chat_id=201, user_id=201)
    await storage.set_data(key, {"role": "resident"})

    post_mock = AsyncMock(
        side_effect=[
            _json_response(
                200,
                {
                    "allowed": True,
                    "plate_number": "AA7777TT",
                    "already_reported": False,
                    "already_reported_by_me": False,
                },
            ),
            _json_response(
                201,
                {
                    "outcome": "created",
                    "complaint_id": 42,
                    "plate_number": "AA7777TT",
                    "reported_at": "2026-12-07T12:15:00+00:00",
                    "reports_count": 1,
                    "supporter_added": False,
                    "s3_key": "claims/2026/12/42.jpg",
                },
            ),
        ]
    )
    monkeypatch.setattr(car_complaint.api_client, "post", post_mock)

    # 1. Click start button -> goes straight to confirmation
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=201,
            chat_id=201,
            data=CarComplaintStartCB(task_id="task-1").pack(),
            update_id=1,
        ),
    )
    assert await storage.get_state(key) == CarComplaintState.waiting_for_confirmation.state

    # 2. Confirm
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=201,
            chat_id=201,
            data=CarComplaintActionCB(action="confirm").pack(),
            update_id=2,
        ),
    )
    assert await storage.get_state(key) is None

    assert post_mock.await_count == 2
    assert post_mock.await_args_list[0].args[0] == "/telegram/car-complaints/preview"
    assert post_mock.await_args_list[1].args[0] == "/telegram/car-complaints"
    assert post_mock.await_args_list[1].kwargs["json"] == {
        "telegram_id": 201,
        "task_id": "task-1",
    }

    send_texts = [m.text for m in bot.sent_methods if m.__class__.__name__ == "SendMessage"]
    assert any("Інформацію передано охороні (#42)" in t for t in send_texts)
    final_msg = [m for m in bot.sent_methods if m.__class__.__name__ == "SendMessage"][-1]
    assert final_msg.reply_markup == kb_main


async def test_complaint_flow_cancel_and_stale_callback(complaint_bot_env, monkeypatch):
    dp, storage = complaint_bot_env
    bot = _make_mock_bot()
    key = StorageKey(bot_id=bot.id, chat_id=202, user_id=202)
    await storage.set_data(key, {"role": "resident"})

    post_mock = AsyncMock(
        return_value=_json_response(
            200,
            {
                "allowed": True,
                "plate_number": "BB1111CC",
                "already_reported": False,
                "already_reported_by_me": False,
            },
        )
    )
    monkeypatch.setattr(car_complaint.api_client, "post", post_mock)

    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=202,
            chat_id=202,
            data=CarComplaintStartCB(task_id="task-2").pack(),
            update_id=1,
        ),
    )
    assert await storage.get_state(key) == CarComplaintState.waiting_for_confirmation.state

    # Cancel on confirmation
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=202,
            chat_id=202,
            data=CarComplaintActionCB(action="cancel").pack(),
            update_id=2,
        ),
    )
    assert await storage.get_state(key) is None
    assert post_mock.await_count == 1

    # Stale confirmation callback -> answered gracefully without calling API
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=202,
            chat_id=202,
            data=CarComplaintActionCB(action="confirm").pack(),
            update_id=3,
        ),
    )
    assert await storage.get_state(key) is None
    assert post_mock.await_count == 1


async def test_complaint_already_reported_by_same_user_stops_at_preview(
    complaint_bot_env, monkeypatch
):
    dp, storage = complaint_bot_env
    bot = _make_mock_bot()
    key = StorageKey(bot_id=bot.id, chat_id=203, user_id=203)
    await storage.set_data(key, {"role": "resident"})

    post_mock = AsyncMock(
        return_value=_json_response(
            200,
            {
                "allowed": True,
                "plate_number": "AA8888BB",
                "already_reported": True,
                "already_reported_by_me": True,
                "existing_complaint_id": 10,
                "reported_at": "2026-12-07T12:10:00+00:00",
                "reports_count": 1,
            },
        )
    )
    monkeypatch.setattr(car_complaint.api_client, "post", post_mock)

    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=203,
            chat_id=203,
            data=CarComplaintStartCB(task_id="task-3").pack(),
            update_id=1,
        ),
    )

    assert await storage.get_state(key) is None
    send_texts = [m.text for m in bot.sent_methods if m.__class__.__name__ == "SendMessage"]
    assert any("Охорону вже проінформовано" in t and "07.12 о 14:10" in t for t in send_texts)


def test_format_local_time_today_vs_previous_day():
    ref_now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    assert car_complaint._format_local_time("2026-12-10T08:15:00+00:00", now=ref_now) == "о 10:15"
    assert car_complaint._format_local_time("2026-12-09T19:30:00+00:00", now=ref_now) == "09.12 о 21:30"
    assert car_complaint._format_local_time(None, now=ref_now) == "нещодавно"


async def test_complaint_supporter_confirmation_and_rate_limit_error(
    complaint_bot_env, monkeypatch
):
    dp, storage = complaint_bot_env
    bot = _make_mock_bot()
    key = StorageKey(bot_id=bot.id, chat_id=204, user_id=204)
    await storage.set_data(key, {"role": "resident"})

    post_mock = AsyncMock(
        side_effect=[
            _json_response(
                200,
                {
                    "allowed": True,
                    "plate_number": "AA8888BB",
                    "already_reported": True,
                    "already_reported_by_me": False,
                    "existing_complaint_id": 10,
                    "reported_at": "2026-12-07T12:10:00+00:00",
                    "reports_count": 1,
                },
            ),
            _json_response(
                200,
                {
                    "outcome": "already_reported",
                    "complaint_id": 10,
                    "plate_number": "AA8888BB",
                    "reported_at": "2026-12-07T12:10:00+00:00",
                    "reports_count": 2,
                    "supporter_added": True,
                },
            ),
            _json_response(
                429,
                {"detail": "Перевищено ліміт повідомлень (5 на годину). Спробуйте пізніше."},
            ),
        ]
    )
    monkeypatch.setattr(car_complaint.api_client, "post", post_mock)

    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=204,
            chat_id=204,
            data=CarComplaintStartCB(task_id="task-4").pack(),
            update_id=1,
        ),
    )
    assert await storage.get_state(key) == CarComplaintState.waiting_for_confirmation.state

    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=204,
            chat_id=204,
            data=CarComplaintActionCB(action="confirm").pack(),
            update_id=2,
        ),
    )

    send_texts = [m.text for m in bot.sent_methods if m.__class__.__name__ == "SendMessage"]
    assert any("Ваше підтвердження додано" in t and "2" in t for t in send_texts)

    # Next attempt gets 429 on preview
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=204,
            chat_id=204,
            data=CarComplaintStartCB(task_id="task-5").pack(),
            update_id=3,
        ),
    )
    assert await storage.get_state(key) is None
    send_texts = [m.text for m in bot.sent_methods if m.__class__.__name__ == "SendMessage"]
    assert any("5 на годину" in t for t in send_texts)


# --- Admin/guard notifications on new_car_complaint ---


async def test_notify_new_car_complaint_sends_photo_with_escaped_html_caption():
    bot = _make_mock_bot()
    storage = MemoryStorage()

    event = {
        "event": "new_car_complaint",
        "complaint_id": 15,
        "plate_number": "AA9090BB",
        "reported_at": "2026-12-07T12:15:00+00:00",
        "photo_url": "https://s3.example/vms-prod/claims/2026/12/15.jpg?sig=1",
        "reporter_name": "<Іван & Ко>",
        "reporter_phone": "380501110060",
        "reporter_address": "вул. Замковецька, 102, кв. 10",
        "recipient_telegram_ids": [1001, 1002],
    }

    await handle_event(bot, event, storage)

    assert bot.send_photo.await_count == 2
    bot.send_message.assert_not_awaited()
    first_kwargs = bot.send_photo.await_args_list[0].kwargs
    assert first_kwargs["chat_id"] == 1001
    assert first_kwargs["photo"] == event["photo_url"]
    assert first_kwargs["parse_mode"] == ParseMode.HTML
    assert "Повідомлення про незареєстроване авто #15" in first_kwargs["caption"]
    assert "AA9090BB" in first_kwargs["caption"]
    assert "07.12.2026 14:15" in first_kwargs["caption"]
    assert "&lt;Іван &amp; Ко&gt;" in first_kwargs["caption"]
    assert "380501110060" in first_kwargs["caption"]
    assert "вул. Замковецька, 102, кв. 10" in first_kwargs["caption"]


async def test_notify_new_car_complaint_falls_back_to_text_and_skips_forbidden():
    bot = _make_mock_bot()
    storage = MemoryStorage()
    method = SendPhoto(chat_id=1, photo="https://example/p.jpg")
    bot.send_photo.side_effect = [
        TelegramBadRequest(method=method, message="failed to get HTTP URL content"),
        TelegramForbiddenError(method=method, message="bot was blocked by the user"),
    ]

    event = {
        "event": "new_car_complaint",
        "complaint_id": 16,
        "plate_number": "KA1212XX",
        "reported_at": "2026-12-07T12:20:00+00:00",
        "photo_url": "https://s3.example/claims/2026/12/16.jpg",
        "reporter_name": "Олег",
        "reporter_phone": "380501234567",
        "reporter_address": None,
        "recipient_telegram_ids": [2001, 2002],
    }

    await handle_event(bot, event, storage)

    assert bot.send_photo.await_count == 2
    # Fallback text only for 2001 (BadRequest), NOT for 2002 (Forbidden)
    bot.send_message.assert_awaited_once()
    msg_kwargs = bot.send_message.await_args.kwargs
    assert msg_kwargs["chat_id"] == 2001
    assert msg_kwargs["parse_mode"] == ParseMode.HTML
    assert "KA1212XX" in msg_kwargs["text"]
