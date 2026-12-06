import html
import logging

import httpx
from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.api import api_client
from src.keyboards import (
    GUARD_BROADCAST_BUTTON_TEXT,
    BroadcastActionCB,
    BroadcastDeleteCB,
    build_broadcast_confirm_keyboard,
    build_broadcast_delete_confirm_keyboard,
    build_broadcast_delete_keyboard,
    get_user_main_keyboard,
    kb_cancel,
)
from src.states import BroadcastState

router = Router()
logger = logging.getLogger(__name__)

MAX_BROADCAST_TEXT_LENGTH = 3800


def format_guard_broadcast_html(raw_text: str) -> str:
    escaped = html.escape(raw_text.strip())
    return f"📢 <b>Повідомлення від охорони:</b>\n\n{escaped}"


async def _clear_broadcast_draft(state: FSMContext) -> dict:
    user_data = await state.get_data()
    await state.update_data(broadcast_text=None, broadcast_recipients_count=None)
    await state.set_state(None)
    return user_data


async def _remove_inline_keyboard(callback: CallbackQuery) -> None:
    if not callback.message:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.message(Command("broadcast"))
@router.message(StateFilter(None), F.text == GUARD_BROADCAST_BUTTON_TEXT)
async def start_broadcast_flow(message: Message, state: FSMContext):
    user_data = await state.get_data()

    try:
        response = await api_client.post(
            "/telegram/broadcast/preview",
            json={"telegram_id": message.from_user.id},
        )
    except httpx.RequestError as exc:
        logger.error("Broadcast preview request failed for %s: %s", message.from_user.id, exc)
        await message.answer("⚠️ Помилка з'єднання з сервером. Спробуйте пізніше.")
        return

    if response.status_code == 403:
        reply_markup = get_user_main_keyboard(user_data) if user_data.get("role") else None
        await message.answer(
            "⛔️ Ця функція доступна лише охоронцям-адміністраторам.",
            reply_markup=reply_markup,
        )
        return

    if response.status_code != 200:
        logger.error(
            "Unexpected broadcast preview response for %s: %s %s",
            message.from_user.id,
            response.status_code,
            response.text,
        )
        await message.answer("⚠️ Помилка сервера. Спробуйте пізніше.")
        return

    payload = response.json()
    recipients_count = int(payload.get("recipients_count", 0))

    await state.update_data(
        is_admin=bool(payload.get("is_admin", user_data.get("is_admin", False))),
        is_superadmin=bool(payload.get("is_superadmin", user_data.get("is_superadmin", False))),
        broadcast_recipients_count=recipients_count,
        broadcast_text=None,
    )
    await state.set_state(BroadcastState.waiting_for_text)

    await message.answer(
        f"📢 <b>Написати всім мешканцям</b>\n\n"
        f"Отримувачів: <b>{recipients_count}</b>\n\n"
        f"Введіть текст повідомлення. До нього автоматично додасться префікс "
        f"«📢 Повідомлення від охорони:».",
        parse_mode=ParseMode.HTML,
        reply_markup=kb_cancel,
    )


@router.message(StateFilter(BroadcastState.waiting_for_text), F.text == "❌ Скасувати")
async def cancel_broadcast_text_step(message: Message, state: FSMContext):
    user_data = await _clear_broadcast_draft(state)
    await message.answer(
        "Розсилку скасовано.",
        reply_markup=get_user_main_keyboard(user_data),
    )


@router.message(StateFilter(BroadcastState.waiting_for_text))
async def receive_broadcast_text(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer(
            "Будь ласка, надішліть текстове повідомлення або натисніть «❌ Скасувати»."
        )
        return

    cleaned_text = message.text.strip()
    if len(cleaned_text) > MAX_BROADCAST_TEXT_LENGTH:
        await message.answer(
            f"⚠️ Текст занадто довгий ({len(cleaned_text)} символів). "
            f"Максимум — {MAX_BROADCAST_TEXT_LENGTH} символів. Скоротіть і надішліть ще раз."
        )
        return

    user_data = await state.get_data()
    recipients_count = int(user_data.get("broadcast_recipients_count", 0))

    await state.update_data(broadcast_text=cleaned_text)
    await state.set_state(BroadcastState.waiting_for_confirmation)

    preview_body = format_guard_broadcast_html(cleaned_text)
    await message.answer(
        f"<b>Попередній перегляд</b> (отримувачів: <b>{recipients_count}</b>):\n\n{preview_body}",
        parse_mode=ParseMode.HTML,
        reply_markup=build_broadcast_confirm_keyboard(recipients_count),
    )


@router.message(StateFilter(BroadcastState.waiting_for_confirmation), F.text == "❌ Скасувати")
async def cancel_broadcast_confirm_step(message: Message, state: FSMContext):
    user_data = await _clear_broadcast_draft(state)
    await message.answer(
        "Розсилку скасовано.",
        reply_markup=get_user_main_keyboard(user_data),
    )


@router.callback_query(StateFilter(BroadcastState.waiting_for_confirmation), BroadcastActionCB.filter())
async def handle_broadcast_confirmation(
    callback: CallbackQuery,
    callback_data: BroadcastActionCB,
    state: FSMContext,
):
    await _remove_inline_keyboard(callback)

    if callback_data.action == "cancel":
        user_data = await _clear_broadcast_draft(state)
        if callback.message:
            await callback.message.answer(
                "Розсилку скасовано.",
                reply_markup=get_user_main_keyboard(user_data),
            )
        await callback.answer()
        return

    if callback_data.action == "edit":
        await state.set_state(BroadcastState.waiting_for_text)
        if callback.message:
            await callback.message.answer(
                "✍️ Введіть новий текст повідомлення:",
                reply_markup=kb_cancel,
            )
        await callback.answer()
        return

    if callback_data.action != "send":
        await callback.answer()
        return

    user_data = await state.get_data()
    broadcast_text = user_data.get("broadcast_text")
    await _clear_broadcast_draft(state)

    if not broadcast_text:
        if callback.message:
            await callback.message.answer(
                "⚠️ Текст повідомлення не знайдено. Почніть спочатку.",
                reply_markup=get_user_main_keyboard(user_data),
            )
        await callback.answer()
        return

    main_kb = get_user_main_keyboard(user_data)

    try:
        response = await api_client.post(
            "/telegram/broadcast",
            json={
                "telegram_id": callback.from_user.id,
                "text": broadcast_text,
            },
        )
    except httpx.RequestError as exc:
        logger.error("Failed to create broadcast for %s: %s", callback.from_user.id, exc)
        if callback.message:
            await callback.message.answer(
                "⚠️ Помилка з'єднання з сервером. Спробуйте пізніше.",
                reply_markup=main_kb,
            )
        await callback.answer()
        return

    if response.status_code == 201:
        data = response.json()
        broadcast_id = data.get("id")
        total_recipients = int(data.get("total_recipients", 0))
        if callback.message:
            if total_recipients == 0:
                await callback.message.answer(
                    "ℹ️ Немає активних користувачів бота для відправки.",
                    reply_markup=main_kb,
                )
            else:
                await callback.message.answer(
                    f"⏳ Розсилку #{broadcast_id} запущено ({total_recipients} отримувачів). "
                    f"Після завершення я надішлю звіт.",
                    reply_markup=main_kb,
                )
    elif response.status_code == 403:
        if callback.message:
            await callback.message.answer(
                "⛔️ У вас немає прав на виконання розсилки.",
                reply_markup=main_kb,
            )
    else:
        logger.error(
            "Failed to start broadcast for %s: %s %s",
            callback.from_user.id,
            response.status_code,
            response.text,
        )
        if callback.message:
            await callback.message.answer(
                "⚠️ Не вдалося запустити розсилку. Спробуйте пізніше.",
                reply_markup=main_kb,
            )

    await callback.answer()


@router.callback_query(BroadcastActionCB.filter())
async def handle_stale_broadcast_callback(callback: CallbackQuery):
    await _remove_inline_keyboard(callback)
    await callback.answer("Ця форма розсилки вже неактуальна.", show_alert=False)


async def _edit_inline_keyboard(callback: CallbackQuery, reply_markup) -> None:
    if not callback.message:
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=reply_markup)
    except TelegramBadRequest:
        pass


@router.callback_query(BroadcastDeleteCB.filter())
async def handle_broadcast_delete_callback(
    callback: CallbackQuery,
    callback_data: BroadcastDeleteCB,
):
    broadcast_id = callback_data.broadcast_id

    if callback_data.action == "ask":
        await _edit_inline_keyboard(callback, build_broadcast_delete_confirm_keyboard(broadcast_id))
        await callback.answer("Підтвердьте видалення розсилки у всіх отримувачів.")
        return

    if callback_data.action == "cancel":
        await _edit_inline_keyboard(callback, build_broadcast_delete_keyboard(broadcast_id))
        await callback.answer("Видалення скасовано.")
        return

    if callback_data.action != "confirm":
        await callback.answer()
        return

    await _remove_inline_keyboard(callback)

    try:
        response = await api_client.post(
            f"/telegram/broadcast/{broadcast_id}/delete",
            json={"telegram_id": callback.from_user.id},
        )
    except httpx.RequestError as exc:
        logger.error("Failed to request broadcast %s deletion: %s", broadcast_id, exc)
        await _edit_inline_keyboard(callback, build_broadcast_delete_keyboard(broadcast_id))
        if callback.message:
            await callback.message.answer("⚠️ Помилка з'єднання з сервером. Спробуйте пізніше.")
        await callback.answer()
        return

    if response.status_code in (200, 202):
        data = response.json()
        total_to_delete = int(data.get("total_to_delete", 0))
        if callback.message:
            if total_to_delete == 0:
                await callback.message.answer("ℹ️ Немає доставлених повідомлень для видалення.")
            else:
                await callback.message.answer(
                    f"⏳ Видалення розсилки #{broadcast_id} запущено ({total_to_delete} повідомлень). "
                    f"Після завершення я надішлю звіт."
                )
    elif response.status_code == 403:
        if callback.message:
            await callback.message.answer("⛔️ Ця функція доступна лише охоронцям-адміністраторам.")
    elif response.status_code in (400, 404, 409):
        detail = response.json().get("detail") or "⚠️ Не вдалося видалити розсилку."
        if callback.message:
            await callback.message.answer(f"⚠️ {detail}")
    else:
        logger.error(
            "Unexpected response deleting broadcast %s: %s %s",
            broadcast_id,
            response.status_code,
            response.text,
        )
        await _edit_inline_keyboard(callback, build_broadcast_delete_keyboard(broadcast_id))
        if callback.message:
            await callback.message.answer("⚠️ Не вдалося запустити видалення. Спробуйте пізніше.")

    await callback.answer()
