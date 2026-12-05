import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("LIVING_COMPLEX_NAME", "TestComplex")
os.environ.setdefault("GUARD_DASHBOARD_URL", "http://localhost")

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import EditMessageText
from aiogram.types import Chat, Message, PhotoSize, Update, User

from src.handlers import car_photo_recognition, car_search, notify
from src.services.stream_listener import handle_event
from src.states import PassState


class FakeRedis:
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self._store:
            return False
        self._store[key] = value
        return True


def _make_photo_update(
    *,
    user_id: int,
    chat_id: int,
    message_id: int = 10,
    media_group_id: str | None = None,
) -> Update:
    msg = Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Tester"),
        photo=[
            PhotoSize(file_id="small_id", file_unique_id="small_u", width=320, height=240, file_size=1024),
            PhotoSize(file_id="large_id", file_unique_id="large_u", width=1280, height=960, file_size=50000),
        ],
        media_group_id=media_group_id,
    )
    return Update(update_id=message_id, message=msg)


def _make_mock_bot():
    bot = MagicMock()
    bot.id = 999
    bot.send_message = AsyncMock()
    bot.edit_message_text = AsyncMock()

    async def fake_download(file, destination):
        destination.write(b"\xff\xd8\xff\xe0test-photo-bytes")

    bot.download = AsyncMock(side_effect=fake_download)

    async def fake_bot_call(method, request_timeout=None):
        return Message(
            message_id=500,
            date=datetime.now(timezone.utc),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", ""),
        )

    bot.side_effect = fake_bot_call
    return bot


@pytest.fixture
def bot_test_env():
    storage = MemoryStorage()
    fake_redis = FakeRedis()
    dp = Dispatcher(storage=storage)
    dp["redis"] = fake_redis

    car_photo_recognition.router._parent_router = None
    car_search.router._parent_router = None
    dp.include_router(car_photo_recognition.router)
    dp.include_router(car_search.router)

    try:
        yield dp, storage, fake_redis
    finally:
        car_photo_recognition.router._parent_router = None
        car_search.router._parent_router = None


async def test_resident_photo_does_not_trigger_recognition_handler(bot_test_env, monkeypatch):
    dp, storage, _ = bot_test_env
    bot = _make_mock_bot()

    key = StorageKey(bot_id=bot.id, chat_id=101, user_id=101)
    await storage.set_data(key, {"role": "resident", "is_admin": False, "is_superadmin": False})

    mock_post_multipart = AsyncMock()
    monkeypatch.setattr(car_photo_recognition.api_client, "post_multipart", mock_post_multipart)

    await dp.feed_update(bot, _make_photo_update(user_id=101, chat_id=101))

    # Resident photo must NEVER trigger car photo recognition upload
    mock_post_multipart.assert_not_awaited()
    bot.download.assert_not_awaited()


async def test_admin_photo_on_main_screen_submits_largest_photo(bot_test_env, monkeypatch):
    dp, storage, _ = bot_test_env
    bot = _make_mock_bot()

    key = StorageKey(bot_id=bot.id, chat_id=202, user_id=202)
    await storage.set_data(key, {"role": "resident", "is_admin": True, "is_superadmin": False})

    fake_resp = MagicMock(status_code=202, text='{"status":"queued","task_id":"abc"}')
    mock_post_multipart = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(car_photo_recognition.api_client, "post_multipart", mock_post_multipart)

    await dp.feed_update(bot, _make_photo_update(user_id=202, chat_id=202))

    # Largest photo downloaded and posted to /telegram/car-photo-recognition
    bot.download.assert_awaited_once()
    downloaded_photo = bot.download.call_args.args[0]
    assert downloaded_photo.file_id == "large_id"

    mock_post_multipart.assert_awaited_once()
    args, kwargs = mock_post_multipart.call_args
    assert args[0] == "/telegram/car-photo-recognition"
    assert kwargs["data"]["telegram_id"] == "202"
    assert kwargs["data"]["chat_id"] == "202"
    assert kwargs["data"]["status_message_id"] == "500"
    filename, content, content_type = kwargs["files"]["photo"]
    assert filename == "large_u.jpg"
    assert content == b"\xff\xd8\xff\xe0test-photo-bytes"
    assert content_type == "image/jpeg"


async def test_admin_photo_in_active_fsm_state_is_not_intercepted(bot_test_env, monkeypatch):
    dp, storage, _ = bot_test_env
    bot = _make_mock_bot()

    key = StorageKey(bot_id=bot.id, chat_id=303, user_id=303)
    await storage.set_data(key, {"role": "resident", "is_admin": True})
    await storage.set_state(key, PassState.waiting_for_value)

    mock_post_multipart = AsyncMock()
    monkeypatch.setattr(car_photo_recognition.api_client, "post_multipart", mock_post_multipart)

    await dp.feed_update(bot, _make_photo_update(user_id=303, chat_id=303))

    mock_post_multipart.assert_not_awaited()
    bot.download.assert_not_awaited()


async def test_admin_media_group_processes_only_first_photo(bot_test_env, monkeypatch):
    dp, storage, _ = bot_test_env
    bot = _make_mock_bot()

    key = StorageKey(bot_id=bot.id, chat_id=404, user_id=404)
    await storage.set_data(key, {"role": "resident", "is_admin": True})

    fake_resp = MagicMock(status_code=202, text='{"status":"queued","task_id":"alb"}')
    mock_post_multipart = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(car_photo_recognition.api_client, "post_multipart", mock_post_multipart)

    await dp.feed_update(bot, _make_photo_update(user_id=404, chat_id=404, message_id=1, media_group_id="grp-1"))
    await dp.feed_update(bot, _make_photo_update(user_id=404, chat_id=404, message_id=2, media_group_id="grp-1"))
    await dp.feed_update(bot, _make_photo_update(user_id=404, chat_id=404, message_id=3, media_group_id="grp-1"))

    assert mock_post_multipart.await_count == 1
    assert bot.download.await_count == 1


async def test_stream_listener_edits_status_message_on_recognition_result():
    bot = _make_mock_bot()
    storage = MemoryStorage()

    event = {
        "event": "car_photo_recognition_result",
        "task_id": "t-1",
        "chat_id": 202,
        "status_message_id": 500,
        "text": "🚘 Номер: AA1234BB (точність: 98.5%)\n✅ Авто зареєстроване в базі ЖК.\n⏱ 320 мс",
    }
    await handle_event(bot, event, storage)

    bot.edit_message_text.assert_awaited_once_with(
        chat_id=202,
        message_id=500,
        text=event["text"],
        parse_mode=None,
    )
    bot.send_message.assert_not_awaited()


async def test_notify_recognition_result_falls_back_to_send_message_when_edit_fails():
    bot = _make_mock_bot()
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=202, message_id=500, text="x"),
        message="Bad Request: message to edit not found",
    )
    storage = MemoryStorage()

    await notify.notify_car_photo_recognition_result(
        bot,
        {
            "chat_id": 202,
            "status_message_id": 500,
            "text": "Fallback result",
        },
        storage,
    )

    bot.send_message.assert_awaited_once_with(
        chat_id=202,
        text="Fallback result",
        parse_mode=None,
    )
