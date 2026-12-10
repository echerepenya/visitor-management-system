import html
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.api import api_client
from src.config import settings
from src.keyboards import (
    CarComplaintActionCB,
    CarComplaintStartCB,
    build_car_complaint_confirm_keyboard,
    get_user_main_keyboard,
)
from src.states import CarComplaintState

router = Router()
logger = logging.getLogger(__name__)


def _format_local_time(raw_iso: str | None, *, now: datetime | None = None) -> str:
    if not raw_iso:
        return "нещодавно"
    try:
        tz = ZoneInfo(settings.TZ)
        dt = datetime.fromisoformat(raw_iso)
        local_dt = dt.astimezone(tz)
        local_now = now.astimezone(tz) if now is not None else datetime.now(tz)
        if local_dt.date() == local_now.date():
            return f"о {local_dt.strftime('%H:%M')}"
        return local_dt.strftime("%d.%m о %H:%M")
    except (ValueError, TypeError):
        return "нещодавно"


def _extract_error_detail(response: httpx.Response, fallback: str) -> str:
    try:
        payload = response.json()
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    except Exception:
        pass
    return fallback


async def _clear_complaint_draft(state: FSMContext) -> dict:
    user_data = await state.get_data()
    await state.update_data(
        complaint_task_id=None,
        complaint_plate=None,
    )
    await state.set_state(None)
    return user_data


async def _remove_inline_keyboard(callback: CallbackQuery) -> None:
    if not callback.message:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


def _build_confirmation_html(
    *,
    plate: str,
    already_reported: bool = False,
    reported_at: str | None = None,
) -> str:
    safe_plate = html.escape(plate)
    if already_reported:
        time_str = html.escape(_format_local_time(reported_at))
        return (
            f"ℹ️ <b>Охорону вже проінформовано про авто <code>{safe_plate}</code> {time_str}</b>\n\n"
            f"Додати ваше підтвердження до цього повідомлення?"
        )
    return (
        f"🚨 <b>Повідомити охорону про незареєстроване авто</b>\n\n"
        f"Авто: <code>{safe_plate}</code>\n\n"
        f"Якщо авто перебуває на території без підстав, підтвердіть подання скарги на це авто — "
        f"фото та номер буде передано охороні для перевірки."
    )


@router.callback_query(CarComplaintStartCB.filter())
async def start_car_complaint_flow(
    callback: CallbackQuery,
    callback_data: CarComplaintStartCB,
    state: FSMContext,
) -> None:
    await _remove_inline_keyboard(callback)

    user_data = await state.get_data()
    main_kb = get_user_main_keyboard(user_data)

    try:
        response = await api_client.post(
            "/telegram/car-complaints/preview",
            json={
                "telegram_id": callback.from_user.id,
                "task_id": callback_data.task_id,
            },
        )
    except httpx.RequestError as exc:
        logger.error("Car complaint preview failed for user=%s: %s", callback.from_user.id, exc)
        if callback.message:
            await callback.message.answer(
                "⚠️ Помилка з'єднання з сервером. Спробуйте пізніше.",
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    if response.status_code != 200:
        detail = _extract_error_detail(
            response,
            "Не вдалося оформити повідомлення. Спробуйте пізніше.",
        )
        prefix = "⏳" if response.status_code == 429 else "⚠️"
        if callback.message:
            await callback.message.answer(
                f"{prefix} {html.escape(detail)}",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    preview = response.json()
    plate = str(preview.get("plate_number") or "")
    already_reported = bool(preview.get("already_reported"))
    already_by_me = bool(preview.get("already_reported_by_me"))
    reported_at = preview.get("reported_at")

    if already_reported and already_by_me:
        time_str = _format_local_time(reported_at)
        if callback.message:
            await callback.message.answer(
                f"ℹ️ Охорону вже проінформовано про авто <code>{html.escape(plate)}</code> "
                f"<b>{html.escape(time_str)}</b>.\n"
                f"Повторне повідомлення надсилати не потрібно.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    await state.update_data(
        complaint_task_id=callback_data.task_id,
        complaint_plate=plate,
    )
    await state.set_state(CarComplaintState.waiting_for_confirmation)

    if callback.message:
        await callback.message.answer(
            _build_confirmation_html(
                plate=plate,
                already_reported=already_reported,
                reported_at=reported_at,
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=build_car_complaint_confirm_keyboard(),
        )
    await callback.answer()


@router.message(StateFilter(CarComplaintState.waiting_for_confirmation), F.text == "❌ Скасувати")
async def cancel_complaint_confirm_step(message: Message, state: FSMContext) -> None:
    user_data = await _clear_complaint_draft(state)
    await message.answer(
        "Надсилання повідомлення скасовано.",
        reply_markup=get_user_main_keyboard(user_data),
    )


@router.callback_query(
    StateFilter(CarComplaintState.waiting_for_confirmation),
    CarComplaintActionCB.filter(),
)
async def handle_complaint_confirmation(
    callback: CallbackQuery,
    callback_data: CarComplaintActionCB,
    state: FSMContext,
) -> None:
    await _remove_inline_keyboard(callback)

    if callback_data.action == "cancel":
        user_data = await _clear_complaint_draft(state)
        if callback.message:
            await callback.message.answer(
                "Надсилання повідомлення скасовано.",
                reply_markup=get_user_main_keyboard(user_data),
            )
        await callback.answer()
        return

    if callback_data.action != "confirm":
        await callback.answer()
        return

    user_data = await state.get_data()
    task_id = user_data.get("complaint_task_id")
    await _clear_complaint_draft(state)
    main_kb = get_user_main_keyboard(user_data)

    if not task_id:
        if callback.message:
            await callback.message.answer(
                "⚠️ Дані повідомлення не знайдено. Надішліть фото авто ще раз.",
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    try:
        response = await api_client.post(
            "/telegram/car-complaints",
            json={
                "telegram_id": callback.from_user.id,
                "task_id": task_id,
            },
        )
    except httpx.RequestError as exc:
        logger.error("Failed to create car complaint for user=%s: %s", callback.from_user.id, exc)
        if callback.message:
            await callback.message.answer(
                "⚠️ Помилка з'єднання з сервером. Спробуйте пізніше.",
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    if response.status_code in (200, 201):
        data = response.json()
        outcome = data.get("outcome")
        plate = html.escape(str(data.get("plate_number") or ""))
        complaint_id = data.get("complaint_id")
        reports_count = int(data.get("reports_count") or 1)
        time_str = html.escape(_format_local_time(data.get("reported_at")))

        if outcome == "created":
            reply_text = (
                f"✅ <b>Інформацію передано охороні (#{complaint_id})</b>\n\n"
                f"Авто: <code>{plate}</code>\n"
                f"Фото та дані збережено в журналі. Дякуємо за небайдужість!"
            )
        elif data.get("supporter_added"):
            reply_text = (
                f"ℹ️ Охорону вже проінформовано про авто <code>{plate}</code> <b>{time_str}</b>.\n"
                f"Ваше підтвердження додано (звернень: <b>{reports_count}</b>). Дякуємо!"
            )
        else:
            reply_text = (
                f"ℹ️ Охорону вже проінформовано про авто <code>{plate}</code> <b>{time_str}</b>.\n"
                f"Повторне повідомлення надсилати не потрібно."
            )

        if callback.message:
            await callback.message.answer(
                reply_text,
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb,
            )
    else:
        detail = _extract_error_detail(
            response,
            "Не вдалося надіслати повідомлення. Спробуйте пізніше.",
        )
        prefix = "⏳" if response.status_code == 429 else "⚠️"
        if callback.message:
            await callback.message.answer(
                f"{prefix} {html.escape(detail)}",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb,
            )

    await callback.answer()


@router.callback_query(CarComplaintActionCB.filter())
async def handle_stale_complaint_callback(callback: CallbackQuery) -> None:
    await _remove_inline_keyboard(callback)
    await callback.answer("Це повідомлення вже неактуальне.", show_alert=False)
