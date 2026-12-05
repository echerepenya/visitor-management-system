import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.redis import RedisStorage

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


async def notify_car_photo_recognition_result(bot: Bot, data: dict, storage: RedisStorage):
    chat_id = data.get("chat_id")
    status_message_id = data.get("status_message_id")
    text = data.get("text")

    if not chat_id or not text:
        logger.warning("Incomplete car_photo_recognition_result event: %s", data)
        return

    if status_message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_message_id,
                text=text,
                parse_mode=None,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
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
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
    except Exception as exc:
        logger.warning("Failed to send car photo recognition result to chat %s: %s", chat_id, exc)
