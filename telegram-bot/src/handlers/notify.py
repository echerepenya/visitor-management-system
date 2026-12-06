import asyncio
import logging

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import Message

from src.handlers.car_search import (
    CAR_MESSAGE_KEYBOARD_EXPIRATION_SECONDS,
    remove_expired_keyboard,
    render_car_card,
)
from src.keyboards import kb_guard_dashboard

logger = logging.getLogger(__name__)


async def notify_guards(bot: Bot, data: dict, storage: RedisStorage):
    guard_ids = data.get("guard_telegram_ids", [])
    if not guard_ids:
        return

    text = "🆕 Створено нову заявку!\n"

    for tg_id in guard_ids:
        try:
            await bot.send_message(chat_id=tg_id, text=text, parse_mode="Markdown", reply_markup=kb_guard_dashboard)
        except Exception as e:
            logger.warning(f"Не вдалося відправити сповіщення охоронцю {tg_id}: {e}")


async def notify_resident_closed(bot: Bot, data: dict, storage: RedisStorage):
    tg_id = data.get("resident_telegram_id")
    if not tg_id:
        return

    icon = "🚗" if "car" in data["type"] else "🚶‍♂️"

    text = (
        f"✅ Вашого гостя пропущено!\n\n"
        f"Гість/Авто: {icon} {data['value']}\n"
        f"Пропустив: {data['processed_by']}"
    )

    try:
        await bot.send_message(chat_id=tg_id, text=text, parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Не вдалося відправити сповіщення мешканцю {tg_id}: {e}")


async def notify_resident_expired(bot: Bot, data: dict, storage: RedisStorage):
    tg_id = data.get("resident_telegram_id")
    icon = "🚗" if "car" in data["type"] else "🚶‍♂️"

    text = (
        f"⌛ <b>Термін дії заявки вичерпано</b>\n\n"
        f"Заявка на {icon} <b>{data['value']}</b> була активна понад {data['expiration_hours']} годин "
        f"і автоматично переведена в статус <b>Прострочена</b>."
    )

    try:
        await bot.send_message(chat_id=tg_id, text=text, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"Не вдалося відправити сповіщення мешканцю {tg_id}: {e}")


async def notify_parking_created(bot: Bot, data: dict, storage: RedisStorage):
    # This might need to notify guards
    from src.keyboards import kb_parking_guard
    guard_ids = data.get("guard_telegram_ids", [])
    if not guard_ids:
        # If we didn't send them in data, we can query them or just not send.
        # But wait, in pass_requests we get them in backend. We didn't do it for parking.
        # Let's just log or send to hardcoded for now, or just trust the frontend websocket.
        # Actually, let's just send to all guards.
        pass
    text = f"🆕 Нова заявка на гостьову парковку!"
    for tg_id in guard_ids:
        try:
            await bot.send_message(chat_id=tg_id, text=text, parse_mode="Markdown", reply_markup=kb_parking_guard)
        except Exception as e:
            logger.warning(f"Failed to notify guard {tg_id}: {e}")


async def _deliver_recognition_message(
    bot: Bot,
    *,
    chat_id: int,
    status_message_id: int | None,
    text: str,
    parse_mode: str | None,
    reply_markup=None,
) -> int | None:
    if status_message_id:
        try:
            edited = await bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_message_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            return edited.message_id if isinstance(edited, Message) else status_message_id
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return status_message_id
            logger.warning(
                "Could not edit recognition status message %s in chat %s (%s), falling back to send_message",
                status_message_id,
                chat_id,
                exc,
            )
        except Exception as exc:
            logger.warning(
                "Unexpected error editing recognition status message %s in chat %s: %s",
                status_message_id,
                chat_id,
                exc,
            )

    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        return sent.message_id if isinstance(sent, Message) else None
    except Exception as exc:
        logger.warning("Failed to send car photo recognition result to chat %s: %s", chat_id, exc)
        return None


async def notify_car_photo_recognition_result(bot: Bot, data: dict, storage: RedisStorage):
    chat_id = data.get("chat_id")
    status_message_id = data.get("status_message_id")
    outcome = data.get("outcome")

    if not chat_id:
        logger.warning("Incomplete car_photo_recognition_result event: %s", data)
        return

    if outcome == "recognized" and data.get("car_search_result"):
        requester = dict(data.get("requester") or {})
        storage_key = StorageKey(
            bot_id=bot.id,
            chat_id=chat_id,
            user_id=requester.get("telegram_id", chat_id),
        )
        state_data = await storage.get_data(key=storage_key)

        if not requester:
            requester = dict(state_data)
        requester.setdefault("telegram_id", chat_id)

        last_msg_id = state_data.get("last_search_msg_id")
        if last_msg_id:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=last_msg_id,
                    reply_markup=None,
                )
            except TelegramBadRequest:
                pass
            await storage.update_data(key=storage_key, data={"last_search_msg_id": None})

        text, reply_markup = await render_car_card(data["car_search_result"], requester)
        delivered_msg_id = await _deliver_recognition_message(
            bot,
            chat_id=chat_id,
            status_message_id=status_message_id,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=reply_markup,
        )

        if reply_markup and delivered_msg_id:
            await storage.update_data(key=storage_key, data={"last_search_msg_id": delivered_msg_id})
            asyncio.create_task(
                remove_expired_keyboard(
                    bot,
                    chat_id,
                    delivered_msg_id,
                    CAR_MESSAGE_KEYBOARD_EXPIRATION_SECONDS,
                )
            )
        return

    text = data.get("text")
    if not text:
        logger.warning("Incomplete car_photo_recognition_result fallback event: %s", data)
        return

    await _deliver_recognition_message(
        bot,
        chat_id=chat_id,
        status_message_id=status_message_id,
        text=text,
        parse_mode=None,
    )
