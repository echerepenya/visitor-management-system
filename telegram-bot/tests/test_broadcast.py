import asyncio
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram import Dispatcher
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageReplyMarkup, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("LIVING_COMPLEX_NAME", "TestComplex")
os.environ.setdefault("GUARD_DASHBOARD_URL", "http://localhost")

from src.handlers import broadcast, car_search, notify  # noqa: E402
from src.handlers.broadcast import MAX_BROADCAST_TEXT_LENGTH, format_guard_broadcast_html  # noqa: E402
from src.keyboards import (  # noqa: E402
    GUARD_BROADCAST_BUTTON_TEXT,
    BroadcastActionCB,
    BroadcastDeleteCB,
    get_guard_keyboard,
    kb_main_guard,
    kb_main_guard_admin,
)
from src.services.stream_listener import handle_event  # noqa: E402
from src.states import BroadcastState  # noqa: E402


def _make_text_update(*, user_id: int, chat_id: int, text: str, message_id: int = 10) -> Update:
    msg = Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Guard"),
        text=text,
    )
    return Update(update_id=message_id, message=msg)


def _make_callback_update(
    *,
    user_id: int,
    chat_id: int,
    data: str,
    message_id: int = 20,
    update_id: int = 20,
) -> Update:
    msg = Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=999, is_bot=True, first_name="Bot"),
        text="preview",
    )
    cb = CallbackQuery(
        id=f"cb_{update_id}",
        from_user=User(id=user_id, is_bot=False, first_name="Guard"),
        chat_instance="inst",
        message=msg,
        data=data,
    )
    return Update(update_id=update_id, callback_query=cb)


def _make_mock_bot():
    bot = MagicMock()
    bot.id = 999
    bot.calls: list = []
    bot.send_message = AsyncMock()

    async def fake_bot_call(method, request_timeout=None):
        bot.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, EditMessageReplyMarkup):
            return True
        return Message(
            message_id=500 + len(bot.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", ""),
        ).as_(bot)

    bot.side_effect = fake_bot_call
    return bot


@pytest.fixture
def bot_env():
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)

    broadcast.router._parent_router = None
    car_search.router._parent_router = None
    dp.include_router(broadcast.router)
    dp.include_router(car_search.router)

    try:
        yield dp, storage
    finally:
        broadcast.router._parent_router = None
        car_search.router._parent_router = None


def test_format_guard_broadcast_html_escapes_special_chars():
    formatted = format_guard_broadcast_html("  КПП №1 <закрито> & ремонт_шлагбаума *тест*  ")
    assert formatted == (
        "📢 <b>Повідомлення від охорони:</b>\n\n"
        "КПП №1 &lt;закрито&gt; &amp; ремонт_шлагбаума *тест*"
    )


def test_guard_keyboard_shows_broadcast_button_only_for_admins():
    assert get_guard_keyboard({"role": "guard", "is_admin": False}) is kb_main_guard
    assert get_guard_keyboard({"role": "guard", "is_admin": True}) is kb_main_guard_admin
    assert get_guard_keyboard({"role": "guard", "is_superadmin": True}) is kb_main_guard_admin
    assert get_guard_keyboard(is_admin=True) is kb_main_guard_admin
    assert get_guard_keyboard(is_admin=False) is kb_main_guard


async def test_broadcast_command_rejected_for_non_admin(bot_env, monkeypatch):
    dp, storage = bot_env
    bot = _make_mock_bot()

    key = StorageKey(bot_id=bot.id, chat_id=1001, user_id=1001)
    await storage.set_data(key=key, data={"role": "resident", "is_admin": False, "telegram_id": 1001})

    async def fake_post(endpoint: str, **kwargs):
        assert endpoint == "/telegram/broadcast/preview"
        return httpx.Response(403, json={"detail": "Guard admin access required"})

    monkeypatch.setattr(broadcast.api_client, "post", fake_post)

    await dp.feed_update(bot, _make_text_update(user_id=1001, chat_id=1001, text="/broadcast"))

    assert await storage.get_state(key=key) is None
    send_calls = [c for c in bot.calls if isinstance(c, SendMessage)]
    assert len(send_calls) == 1
    assert "охоронцям-адміністраторам" in send_calls[0].text


async def test_broadcast_full_fsm_flow_button_preview_and_send(bot_env, monkeypatch):
    dp, storage = bot_env
    bot = _make_mock_bot()
    user_id = 2002

    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    await storage.set_data(key=key, data={"role": "guard", "is_admin": True, "telegram_id": user_id})

    api_calls: list[tuple[str, dict]] = []

    async def fake_post(endpoint: str, **kwargs):
        api_calls.append((endpoint, kwargs.get("json", {})))
        if endpoint == "/telegram/broadcast/preview":
            return httpx.Response(
                200,
                json={"allowed": True, "recipients_count": 42, "is_admin": True, "is_superadmin": False},
            )
        if endpoint == "/telegram/broadcast":
            return httpx.Response(201, json={"id": 7, "status": "pending", "total_recipients": 42})
        raise AssertionError(f"Unexpected endpoint {endpoint}")

    monkeypatch.setattr(broadcast.api_client, "post", fake_post)

    # Step 1: press menu button
    await dp.feed_update(
        bot,
        _make_text_update(user_id=user_id, chat_id=user_id, text=GUARD_BROADCAST_BUTTON_TEXT, message_id=1),
    )
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_text.state

    # Step 2: send message text
    raw_msg = "КПП №1 закрито до 14:00 <ремонт> & проїзд через КПП_2"
    await dp.feed_update(
        bot,
        _make_text_update(user_id=user_id, chat_id=user_id, text=raw_msg, message_id=2),
    )
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_confirmation.state

    send_calls = [c for c in bot.calls if isinstance(c, SendMessage)]
    preview_call = send_calls[-1]
    assert preview_call.parse_mode == ParseMode.HTML
    assert "📢 <b>Повідомлення від охорони:</b>" in preview_call.text
    assert "&lt;ремонт&gt; &amp; проїзд через КПП_2" in preview_call.text

    # Step 3: click confirm button
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=user_id,
            chat_id=user_id,
            data=BroadcastActionCB(action="send").pack(),
            message_id=502,
            update_id=3,
        ),
    )
    assert await storage.get_state(key=key) is None
    assert api_calls == [
        ("/telegram/broadcast/preview", {"telegram_id": user_id}),
        ("/telegram/broadcast", {"telegram_id": user_id, "text": raw_msg}),
    ]

    final_send = [c for c in bot.calls if isinstance(c, SendMessage)][-1]
    assert "#7" in final_send.text
    assert "42" in final_send.text
    assert final_send.reply_markup is kb_main_guard_admin


async def test_broadcast_fsm_validation_edit_and_cancel(bot_env, monkeypatch):
    dp, storage = bot_env
    bot = _make_mock_bot()
    user_id = 3003

    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    await storage.set_data(key=key, data={"role": "guard", "is_admin": True, "telegram_id": user_id})

    async def fake_post(endpoint: str, **kwargs):
        assert endpoint == "/telegram/broadcast/preview"
        return httpx.Response(
            200,
            json={"allowed": True, "recipients_count": 10, "is_admin": True, "is_superadmin": False},
        )

    monkeypatch.setattr(broadcast.api_client, "post", fake_post)

    await dp.feed_update(bot, _make_text_update(user_id=user_id, chat_id=user_id, text="/broadcast", message_id=1))
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_text.state

    # Overlong text stays in waiting_for_text
    await dp.feed_update(
        bot,
        _make_text_update(
            user_id=user_id,
            chat_id=user_id,
            text="x" * (MAX_BROADCAST_TEXT_LENGTH + 10),
            message_id=2,
        ),
    )
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_text.state

    # Valid text moves to confirmation
    await dp.feed_update(
        bot,
        _make_text_update(user_id=user_id, chat_id=user_id, text="Перший варіант", message_id=3),
    )
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_confirmation.state

    # Edit moves back to waiting_for_text
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=user_id,
            chat_id=user_id,
            data=BroadcastActionCB(action="edit").pack(),
            message_id=503,
            update_id=4,
        ),
    )
    assert await storage.get_state(key=key) == BroadcastState.waiting_for_text.state

    # Cancel clears state and restores guard admin keyboard
    await dp.feed_update(
        bot,
        _make_text_update(user_id=user_id, chat_id=user_id, text="❌ Скасувати", message_id=5),
    )
    assert await storage.get_state(key=key) is None
    last_send = [c for c in bot.calls if isinstance(c, SendMessage)][-1]
    assert last_send.reply_markup is kb_main_guard_admin


async def test_process_guard_broadcast_handles_retry_forbidden_and_reports_summary(monkeypatch):
    bot = _make_mock_bot()
    attempts: dict[int, int] = {}

    async def fake_send_message(chat_id: int, text: str, parse_mode=None, reply_markup=None):
        attempts[chat_id] = attempts.get(chat_id, 0) + 1
        if chat_id == 102 and attempts[chat_id] == 1:
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Too Many Requests: retry after 0",
                retry_after=0,
            )
        if chat_id == 103:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Forbidden: bot was blocked by the user",
            )
        return MagicMock(message_id=5000 + chat_id)

    bot.send_message = AsyncMock(side_effect=fake_send_message)

    patch_calls: list[tuple[str, dict]] = []

    async def fake_patch(endpoint: str, **kwargs):
        patch_calls.append((endpoint, kwargs.get("json", {})))
        return httpx.Response(200, json={"id": 15, "status": kwargs["json"]["status"]})

    monkeypatch.setattr(notify.api_client, "patch", fake_patch)
    monkeypatch.setattr(notify, "BROADCAST_SEND_DELAY_SECONDS", 0)

    await notify.process_guard_broadcast(
        bot,
        {
            "broadcast_id": 15,
            "sender_telegram_id": 900,
            "text": "Ворота №2 відкрито",
            "recipient_telegram_ids": [101, 102, 103],
        },
    )

    assert patch_calls == [
        ("/telegram/broadcast/15/status", {"status": "in_progress", "sent_count": 0, "failed_count": 0}),
        (
            "/telegram/broadcast/15/status",
            {
                "status": "completed",
                "sent_count": 2,
                "failed_count": 1,
                "deliveries": [
                    {"recipient_telegram_id": 101, "message_id": 5101},
                    {"recipient_telegram_id": 102, "message_id": 5102},
                ],
            },
        ),
    ]
    assert attempts[101] == 1
    assert attempts[102] == 2
    assert attempts[103] == 1

    # Verify summary sent to sender with delete button
    summary_call = bot.send_message.call_args_list[-1]
    assert summary_call.kwargs["chat_id"] == 900
    assert summary_call.kwargs["parse_mode"] == ParseMode.HTML
    assert "Розсилку #15 завершено" in summary_call.kwargs["text"]
    assert "Доставлено: <b>2</b> / 3" in summary_call.kwargs["text"]
    assert "Не доставлено: <b>1</b>" in summary_call.kwargs["text"]
    assert summary_call.kwargs["reply_markup"] is not None
    delete_btn = summary_call.kwargs["reply_markup"].inline_keyboard[0][0]
    assert "Видалити" in delete_btn.text


async def test_broadcast_delete_callback_ask_cancel_and_confirm(bot_env, monkeypatch):
    dp, _ = bot_env
    bot = _make_mock_bot()
    user_id = 4004

    api_calls: list[tuple[str, dict]] = []

    async def fake_post(endpoint: str, **kwargs):
        api_calls.append((endpoint, kwargs.get("json", {})))
        return httpx.Response(202, json={"id": 15, "status": "deleting", "total_to_delete": 2})

    monkeypatch.setattr(broadcast.api_client, "post", fake_post)

    # 1. Click "🗑 Видалити у всіх" -> switches to confirm keyboard
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=user_id,
            chat_id=user_id,
            data=BroadcastDeleteCB(action="ask", broadcast_id=15).pack(),
            update_id=10,
        ),
    )
    edit_calls = [c for c in bot.calls if isinstance(c, EditMessageReplyMarkup)]
    assert len(edit_calls) == 1
    assert edit_calls[-1].reply_markup.inline_keyboard[0][0].text.startswith("⚠️ Так")

    # 2. Click "↩️ Скасувати" -> restores delete button
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=user_id,
            chat_id=user_id,
            data=BroadcastDeleteCB(action="cancel", broadcast_id=15).pack(),
            update_id=11,
        ),
    )
    edit_calls = [c for c in bot.calls if isinstance(c, EditMessageReplyMarkup)]
    assert len(edit_calls) == 2
    assert edit_calls[-1].reply_markup.inline_keyboard[0][0].text == "🗑 Видалити у всіх"

    # 3. Click "⚠️ Так, видалити у всіх" -> calls backend delete endpoint
    await dp.feed_update(
        bot,
        _make_callback_update(
            user_id=user_id,
            chat_id=user_id,
            data=BroadcastDeleteCB(action="confirm", broadcast_id=15).pack(),
            update_id=12,
        ),
    )
    assert api_calls == [("/telegram/broadcast/15/delete", {"telegram_id": user_id})]
    send_calls = [c for c in bot.calls if isinstance(c, SendMessage)]
    assert "Видалення розсилки #15 запущено (2 повідомлень)" in send_calls[-1].text


async def test_process_guard_broadcast_delete_handles_retry_bad_request_and_reports(monkeypatch):
    bot = _make_mock_bot()
    attempts: dict[int, int] = {}

    async def fake_delete_message(chat_id: int, message_id: int):
        attempts[chat_id] = attempts.get(chat_id, 0) + 1
        if chat_id == 102 and attempts[chat_id] == 1:
            raise TelegramRetryAfter(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="Too Many Requests: retry after 0",
                retry_after=0,
            )
        if chat_id == 103:
            raise TelegramBadRequest(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id),
                message="Bad Request: message can't be deleted for everyone",
            )
        return True

    bot.delete_message = AsyncMock(side_effect=fake_delete_message)
    bot.send_message = AsyncMock(return_value=MagicMock())

    patch_calls: list[tuple[str, dict]] = []

    async def fake_patch(endpoint: str, **kwargs):
        patch_calls.append((endpoint, kwargs.get("json", {})))
        return httpx.Response(200, json={"id": 15, "deleted_count": 2, "delete_failed_count": 1})

    monkeypatch.setattr(notify.api_client, "patch", fake_patch)
    monkeypatch.setattr(notify, "BROADCAST_SEND_DELAY_SECONDS", 0)

    await notify.process_guard_broadcast_delete(
        bot,
        {
            "broadcast_id": 15,
            "requester_telegram_id": 900,
            "deliveries": [
                {"chat_id": 101, "message_id": 5101},
                {"chat_id": 102, "message_id": 5102},
                {"chat_id": 103, "message_id": 5103},
            ],
        },
    )

    assert patch_calls == [
        (
            "/telegram/broadcast/15/delete-status",
            {
                "deleted_count": 2,
                "delete_failed_count": 1,
                "deleted_recipient_ids": [101, 102],
            },
        )
    ]
    assert attempts[101] == 1
    assert attempts[102] == 2
    assert attempts[103] == 1

    summary_call = bot.send_message.call_args_list[-1]
    assert summary_call.kwargs["chat_id"] == 900
    assert "Видалення розсилки #15 завершено" in summary_call.kwargs["text"]
    assert "Видалено: <b>2</b> / 3" in summary_call.kwargs["text"]
    assert "Не вдалося видалити: <b>1</b>" in summary_call.kwargs["text"]


async def test_stream_listener_dispatches_guard_broadcast_delete_in_background(monkeypatch):
    bot = _make_mock_bot()
    storage = MemoryStorage()
    called = asyncio.Event()

    async def fake_process_delete(b, data):
        assert data["broadcast_id"] == 77
        called.set()

    monkeypatch.setattr(notify, "process_guard_broadcast_delete", fake_process_delete)

    await handle_event(
        bot,
        {
            "event": "guard_broadcast_delete",
            "broadcast_id": 77,
            "requester_telegram_id": 900,
            "deliveries": [{"chat_id": 101, "message_id": 5101}],
        },
        storage,
    )

    await asyncio.wait_for(called.wait(), timeout=2.0)


async def test_stream_listener_dispatches_guard_broadcast_in_background(monkeypatch):
    bot = _make_mock_bot()
    storage = MemoryStorage()
    called = asyncio.Event()

    async def fake_process(b, data):
        assert data["broadcast_id"] == 99
        called.set()

    monkeypatch.setattr(notify, "process_guard_broadcast", fake_process)

    await handle_event(
        bot,
        {
            "event": "guard_broadcast",
            "broadcast_id": 99,
            "sender_telegram_id": 900,
            "text": "Тест",
            "recipient_telegram_ids": [101],
        },
        storage,
    )

    await asyncio.wait_for(called.wait(), timeout=2.0)


async def test_process_guard_broadcast_plain_without_prefix(monkeypatch):
    bot = _make_mock_bot()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=7001))

    async def fake_patch(endpoint: str, **kwargs):
        return httpx.Response(200, json={"id": 42})

    monkeypatch.setattr(notify.api_client, "patch", fake_patch)
    monkeypatch.setattr(notify, "BROADCAST_SEND_DELAY_SECONDS", 0)

    await notify.process_guard_broadcast(
        bot,
        {
            "broadcast_id": 42,
            "sender_telegram_id": None,
            "text": "Привіт <сусіди> & всі!",
            "recipient_telegram_ids": [101, 102],
            "include_guard_prefix": False,
            "parse_mode": "plain",
        },
    )

    assert bot.send_message.await_count == 2
    for call in bot.send_message.call_args_list:
        assert call.kwargs["text"] == "Привіт <сусіди> & всі!"
        assert call.kwargs["parse_mode"] is None


async def test_process_guard_broadcast_html_without_prefix(monkeypatch):
    bot = _make_mock_bot()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=7002))

    async def fake_patch(endpoint: str, **kwargs):
        return httpx.Response(200, json={"id": 43})

    monkeypatch.setattr(notify.api_client, "patch", fake_patch)
    monkeypatch.setattr(notify, "BROADCAST_SEND_DELAY_SECONDS", 0)

    await notify.process_guard_broadcast(
        bot,
        {
            "broadcast_id": 43,
            "sender_telegram_id": None,
            "text": "<b>Нові функції</b>\nПеревірка авто за фото",
            "recipient_telegram_ids": [201],
            "include_guard_prefix": False,
            "parse_mode": "html",
        },
    )

    assert bot.send_message.await_count == 1
    call = bot.send_message.call_args_list[0]
    assert call.kwargs["chat_id"] == 201
    assert call.kwargs["text"] == "<b>Нові функції</b>\nПеревірка авто за фото"
    assert call.kwargs["parse_mode"] == ParseMode.HTML
