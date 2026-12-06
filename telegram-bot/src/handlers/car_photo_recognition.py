from io import BytesIO
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from redis.asyncio import Redis

from src.api import api_client

logger = logging.getLogger(__name__)

router = Router()

MEDIA_GROUP_LOCK_TTL_SECONDS = 30


class IsResidentFilter(BaseFilter):
    """Allows car photo recognition only for authorized residents (excluding guards)."""

    async def __call__(self, message: Message, state: FSMContext | None = None) -> bool:
        if state is None:
            return False
        state_data = await state.get_data()
        return state_data.get("role") == "resident"


async def _safe_edit_status(status_msg: Message, text: str) -> None:
    try:
        await status_msg.edit_text(text, parse_mode=None)
    except TelegramBadRequest as exc:
        logger.warning("Failed to edit recognition status message %s: %s", status_msg.message_id, exc)


@router.message(StateFilter(None), F.photo, IsResidentFilter())
async def handle_resident_car_photo(
    message: Message,
    bot: Bot,
    redis: Redis,
) -> None:
    if not message.from_user or not message.photo:
        return

    if message.media_group_id:
        lock_key = f"car_photo_media_group:{message.chat.id}:{message.media_group_id}"
        acquired = await redis.set(lock_key, "1", ex=MEDIA_GROUP_LOCK_TTL_SECONDS, nx=True)
        if not acquired:
            logger.debug(
                "Skipping extra photo in media_group=%s for chat=%s",
                message.media_group_id,
                message.chat.id,
            )
            return

    initial_text = (
        "⏳ Аналізую перше фото з альбому..."
        if message.media_group_id
        else "⏳ Аналізую фото..."
    )
    status_msg = await message.answer(initial_text, parse_mode=None)

    largest_photo = message.photo[-1]
    photo_buffer = BytesIO()

    try:
        await bot.download(largest_photo, destination=photo_buffer)
        photo_bytes = photo_buffer.getvalue()
        if not photo_bytes:
            await _safe_edit_status(
                status_msg,
                "⚠️ Не вдалося завантажити фото з Telegram.\n"
                "✍️ Введіть номер авто вручну повідомленням у чат, щоб перевірити його звичайним способом.",
            )
            return

        response = await api_client.post_multipart(
            "/telegram/car-photo-recognition",
            data={
                "telegram_id": str(message.from_user.id),
                "chat_id": str(message.chat.id),
                "status_message_id": str(status_msg.message_id),
            },
            files={
                "photo": (
                    f"{largest_photo.file_unique_id}.jpg",
                    photo_bytes,
                    "image/jpeg",
                )
            },
        )

        if response.status_code == 202:
            logger.info(
                "Car photo recognition queued for user=%s chat=%s msg=%s",
                message.from_user.id,
                message.chat.id,
                status_msg.message_id,
            )
            return

        if response.status_code == 429:
            await _safe_edit_status(
                status_msg,
                "⏳ Перевищено ліміт розпізнавання (5 фото на хвилину).\n"
                "Спробуйте через хвилину або введіть номер авто вручну повідомленням у чат.",
            )
            return

        if response.status_code == 403:
            await _safe_edit_status(status_msg, "⛔️ Недостатньо прав для перевірки фото.")
            return

        logger.error(
            "Backend rejected car photo recognition for user=%s: status=%s body=%s",
            message.from_user.id,
            response.status_code,
            response.text,
        )
        await _safe_edit_status(
            status_msg,
            "⚠️ Сервіс розпізнавання тимчасово недоступний.\n"
            "✍️ Введіть номер авто вручну повідомленням у чат, щоб перевірити його звичайним способом.",
        )

    except Exception as exc:
        logger.error("Failed to submit car photo recognition for user=%s: %s", message.from_user.id, exc)
        await _safe_edit_status(
            status_msg,
            "⚠️ Сервіс розпізнавання тимчасово недоступний.\n"
            "✍️ Введіть номер авто вручну повідомленням у чат, щоб перевірити його звичайним способом.",
        )
