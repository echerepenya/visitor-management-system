import asyncio
import html
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import Message

from src.api import api_client
from src.config import settings
from src.handlers.broadcast import format_guard_broadcast_html
from src.handlers.car_search import (
    CAR_MESSAGE_KEYBOARD_EXPIRATION_SECONDS,
    remove_expired_keyboard,
    render_car_card,
)
from src.keyboards import (
    build_broadcast_delete_keyboard,
    build_car_complaint_start_keyboard,
    kb_guard_dashboard,
)

logger = logging.getLogger(__name__)

CAR_COMPLAINT_KEYBOARD_EXPIRATION_SECONDS = 900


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
        keyboard_expiration_seconds = CAR_MESSAGE_KEYBOARD_EXPIRATION_SECONDS

        if not data["car_search_result"].get("found"):
            complaint_eligible = data.get("complaint_eligible")
            complaint_hint = data.get("complaint_hint")
            task_id = data.get("task_id")

            if complaint_eligible is True and task_id:
                reply_markup = build_car_complaint_start_keyboard(str(task_id))
                keyboard_expiration_seconds = CAR_COMPLAINT_KEYBOARD_EXPIRATION_SECONDS
            elif complaint_eligible is False and complaint_hint:
                text = f"{text}\n\n{complaint_hint}"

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
                    keyboard_expiration_seconds,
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


BROADCAST_SEND_DELAY_SECONDS = 0.05
_background_broadcast_tasks: set[asyncio.Task] = set()


async def _update_broadcast_status(
    broadcast_id: int,
    *,
    status: str,
    sent_count: int,
    failed_count: int,
    deliveries: list[dict[str, int]] | None = None,
) -> None:
    payload: dict = {
        "status": status,
        "sent_count": sent_count,
        "failed_count": failed_count,
    }
    if deliveries:
        payload["deliveries"] = deliveries

    try:
        response = await api_client.patch(
            f"/telegram/broadcast/{broadcast_id}/status",
            json=payload,
        )
        if response.status_code != 200:
            logger.warning(
                "Failed to update broadcast %s status to %s: %s %s",
                broadcast_id,
                status,
                response.status_code,
                response.text,
            )
    except Exception as exc:
        logger.warning("Error updating broadcast %s status to %s: %s", broadcast_id, status, exc)


async def _send_broadcast_to_recipient(
    bot: Bot,
    chat_id: int,
    text: str,
    *,
    parse_mode: ParseMode | None = ParseMode.HTML,
) -> int | None:
    for attempt in range(2):
        try:
            sent = await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
            )
            return getattr(sent, "message_id", None)
        except TelegramRetryAfter as exc:
            if attempt == 0:
                logger.warning(
                    "Rate limited while broadcasting to %s; retrying after %ss",
                    chat_id,
                    exc.retry_after,
                )
                await asyncio.sleep(exc.retry_after)
                continue
            logger.warning("Broadcast to %s failed after retry: %s", chat_id, exc)
            return None
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            logger.warning("Broadcast delivery failed for %s: %s", chat_id, exc)
            return None
        except Exception as exc:
            logger.warning("Unexpected error delivering broadcast to %s: %s", chat_id, exc)
            return None
    return None


def _prepare_broadcast_message(data: dict) -> tuple[str, ParseMode | None]:
    raw_text = str(data.get("text") or "")
    include_guard_prefix = data.get("include_guard_prefix", True)
    requested_parse_mode = str(data.get("parse_mode") or "").strip().lower()

    if include_guard_prefix:
        return format_guard_broadcast_html(raw_text), ParseMode.HTML

    cleaned = raw_text.strip()
    if requested_parse_mode == "html":
        return cleaned, ParseMode.HTML
    return cleaned, None


async def process_guard_broadcast(bot: Bot, data: dict) -> None:
    broadcast_id = data.get("broadcast_id")
    sender_telegram_id = data.get("sender_telegram_id")
    raw_text = data.get("text")
    recipient_ids = data.get("recipient_telegram_ids") or []

    if not broadcast_id or not raw_text:
        logger.warning("Incomplete guard_broadcast event: %s", data)
        return

    rendered_text, telegram_parse_mode = _prepare_broadcast_message(data)
    sent_count = 0
    failed_count = 0
    deliveries: list[dict[str, int]] = []

    await _update_broadcast_status(
        broadcast_id,
        status="in_progress",
        sent_count=0,
        failed_count=0,
    )

    try:
        for index, recipient_id in enumerate(recipient_ids):
            message_id = await _send_broadcast_to_recipient(
                bot,
                recipient_id,
                rendered_text,
                parse_mode=telegram_parse_mode,
            )
            if message_id is not None:
                sent_count += 1
                deliveries.append(
                    {
                        "recipient_telegram_id": recipient_id,
                        "message_id": message_id,
                    }
                )
            else:
                failed_count += 1

            if BROADCAST_SEND_DELAY_SECONDS > 0 and index < len(recipient_ids) - 1:
                await asyncio.sleep(BROADCAST_SEND_DELAY_SECONDS)

        final_status = "completed"
    except Exception as exc:
        logger.error("Fatal error processing broadcast %s: %s", broadcast_id, exc)
        final_status = "failed"

    await _update_broadcast_status(
        broadcast_id,
        status=final_status,
        sent_count=sent_count,
        failed_count=failed_count,
        deliveries=deliveries,
    )

    if sender_telegram_id:
        total = len(recipient_ids)
        header = (
            f"✅ <b>Розсилку #{broadcast_id} завершено</b>"
            if final_status == "completed"
            else f"⚠️ <b>Розсилку #{broadcast_id} перервано через помилку</b>"
        )
        summary = (
            f"{header}\n\n"
            f"Доставлено: <b>{sent_count}</b> / {total}\n"
            f"Не доставлено: <b>{failed_count}</b>"
        )
        reply_markup = build_broadcast_delete_keyboard(broadcast_id) if sent_count > 0 else None
        try:
            await bot.send_message(
                chat_id=sender_telegram_id,
                text=summary,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except Exception as exc:
            logger.warning(
                "Failed to send broadcast %s summary to sender %s: %s",
                broadcast_id,
                sender_telegram_id,
                exc,
            )


async def notify_guard_broadcast(bot: Bot, data: dict, storage: RedisStorage) -> None:
    task = asyncio.create_task(process_guard_broadcast(bot, data))
    _background_broadcast_tasks.add(task)
    task.add_done_callback(_background_broadcast_tasks.discard)


async def _update_broadcast_delete_status(
    broadcast_id: int,
    *,
    deleted_count: int,
    delete_failed_count: int,
    deleted_recipient_ids: list[int],
) -> None:
    try:
        response = await api_client.patch(
            f"/telegram/broadcast/{broadcast_id}/delete-status",
            json={
                "deleted_count": deleted_count,
                "delete_failed_count": delete_failed_count,
                "deleted_recipient_ids": deleted_recipient_ids,
            },
        )
        if response.status_code != 200:
            logger.warning(
                "Failed to update broadcast %s delete status: %s %s",
                broadcast_id,
                response.status_code,
                response.text,
            )
    except Exception as exc:
        logger.warning("Error updating broadcast %s delete status: %s", broadcast_id, exc)


async def _delete_broadcast_message(bot: Bot, chat_id: int, message_id: int) -> bool:
    for attempt in range(2):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True
        except TelegramRetryAfter as exc:
            if attempt == 0:
                logger.warning(
                    "Rate limited while deleting broadcast msg %s in chat %s; retrying after %ss",
                    message_id,
                    chat_id,
                    exc.retry_after,
                )
                await asyncio.sleep(exc.retry_after)
                continue
            logger.warning(
                "Deleting broadcast msg %s in chat %s failed after retry: %s",
                message_id,
                chat_id,
                exc,
            )
            return False
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            logger.warning("Could not delete broadcast msg %s in chat %s: %s", message_id, chat_id, exc)
            return False
        except Exception as exc:
            logger.warning(
                "Unexpected error deleting broadcast msg %s in chat %s: %s",
                message_id,
                chat_id,
                exc,
            )
            return False
    return False


async def process_guard_broadcast_delete(bot: Bot, data: dict) -> None:
    broadcast_id = data.get("broadcast_id")
    requester_telegram_id = data.get("requester_telegram_id")
    deliveries = data.get("deliveries") or []

    if not broadcast_id:
        logger.warning("Incomplete guard_broadcast_delete event: %s", data)
        return

    deleted_count = 0
    delete_failed_count = 0
    deleted_recipient_ids: list[int] = []

    for index, item in enumerate(deliveries):
        chat_id = item.get("chat_id")
        message_id = item.get("message_id")
        if chat_id is None or message_id is None:
            delete_failed_count += 1
            continue

        deleted = await _delete_broadcast_message(bot, chat_id, message_id)
        if deleted:
            deleted_count += 1
            deleted_recipient_ids.append(chat_id)
        else:
            delete_failed_count += 1

        if BROADCAST_SEND_DELAY_SECONDS > 0 and index < len(deliveries) - 1:
            await asyncio.sleep(BROADCAST_SEND_DELAY_SECONDS)

    await _update_broadcast_delete_status(
        broadcast_id,
        deleted_count=deleted_count,
        delete_failed_count=delete_failed_count,
        deleted_recipient_ids=deleted_recipient_ids,
    )

    if requester_telegram_id:
        total = len(deliveries)
        summary = (
            f"🗑 <b>Видалення розсилки #{broadcast_id} завершено</b>\n\n"
            f"Видалено: <b>{deleted_count}</b> / {total}\n"
            f"Не вдалося видалити: <b>{delete_failed_count}</b>"
        )
        try:
            await bot.send_message(
                chat_id=requester_telegram_id,
                text=summary,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.warning(
                "Failed to send broadcast %s deletion summary to %s: %s",
                broadcast_id,
                requester_telegram_id,
                exc,
            )


async def notify_guard_broadcast_delete(bot: Bot, data: dict, storage: RedisStorage) -> None:
    task = asyncio.create_task(process_guard_broadcast_delete(bot, data))
    _background_broadcast_tasks.add(task)
    task.add_done_callback(_background_broadcast_tasks.discard)


def _format_complaint_datetime(raw_iso: str | None) -> str:
    if not raw_iso:
        return "невідомо"
    try:
        dt = datetime.fromisoformat(raw_iso)
        return dt.astimezone(ZoneInfo(settings.TZ)).strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError):
        return "невідомо"


def format_new_car_complaint_html(data: dict) -> str:
    complaint_id = data.get("complaint_id")
    plate = html.escape(str(data.get("plate_number") or "Невідомо"))
    time_str = html.escape(_format_complaint_datetime(data.get("reported_at")))

    reporter_name = data.get("reporter_name")
    reporter_phone = data.get("reporter_phone")
    reporter_address = data.get("reporter_address")

    reporter_parts: list[str] = []
    if reporter_name:
        reporter_parts.append(html.escape(str(reporter_name)))
    if reporter_phone:
        safe_phone = f"<code>{html.escape(str(reporter_phone))}</code>"
        reporter_parts.append(f"({safe_phone})" if reporter_parts else safe_phone)
    reporter_line = " ".join(reporter_parts) if reporter_parts else "Невідомо"

    lines = [
        f"🚨 <b>Повідомлення про незареєстроване авто #{complaint_id}</b>",
        "",
        f"🚗 Номер: <code>{plate}</code>",
        f"🕒 Час: {time_str}",
        f"👤 Мешканець: {reporter_line}",
    ]
    if reporter_address:
        lines.append(f"🏠 Адреса: {html.escape(str(reporter_address))}")

    return "\n".join(lines)


async def notify_new_car_complaint(bot: Bot, data: dict, storage: RedisStorage) -> None:
    recipient_ids = data.get("recipient_telegram_ids") or []
    if not recipient_ids:
        return

    caption = format_new_car_complaint_html(data)
    photo_url = data.get("photo_url")

    for tg_id in recipient_ids:
        if photo_url:
            try:
                await bot.send_photo(
                    chat_id=tg_id,
                    photo=photo_url,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
                continue
            except TelegramForbiddenError as exc:
                logger.warning("Cannot send car complaint photo to %s (forbidden): %s", tg_id, exc)
                continue
            except Exception as exc:
                logger.warning(
                    "Failed to send car complaint photo to %s (%s), falling back to text",
                    tg_id,
                    exc,
                )

        try:
            await bot.send_message(
                chat_id=tg_id,
                text=caption,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.warning("Failed to send car complaint text notification to %s: %s", tg_id, exc)
