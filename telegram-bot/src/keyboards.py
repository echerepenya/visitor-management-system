from aiogram.filters.callback_data import CallbackData


from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton,
)

from src.config import settings

# 1. Auth Button
kb_auth = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📱 Надіслати номер телефону", request_contact=True)]
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
    input_field_placeholder="Натисніть кнопку знизу..."
)

# 2. Main menu
kb_main = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎫 Замовити перепустку")],
        [KeyboardButton(text="👮 Контакти охорони"), KeyboardButton(text="📂 Більше...")]
    ],
    resize_keyboard=True,
    input_field_placeholder="Оберіть дію..."
)

kb_additional_services = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🅿️ Гостьова парковка")],
        [KeyboardButton(text="ℹ️ Мої дані")],
        [KeyboardButton(text="◀️ Головне меню")]
    ],
    resize_keyboard=True,
    input_field_placeholder="Більше..."
)

GUARD_BROADCAST_BUTTON_TEXT = "📢 Написати всім мешканцям"

kb_main_guard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚗 Чия це машина?")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Введіть номер авто для пошуку..."
)

kb_main_guard_admin = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚗 Чия це машина?")],
        [KeyboardButton(text=GUARD_BROADCAST_BUTTON_TEXT)],
    ],
    resize_keyboard=True,
    input_field_placeholder="Введіть номер авто для пошуку..."
)


def get_guard_keyboard(
    user_data: dict | None = None,
    *,
    is_admin: bool = False,
    is_superadmin: bool = False,
) -> ReplyKeyboardMarkup:
    has_admin_access = bool(is_admin or is_superadmin)
    if user_data:
        has_admin_access = has_admin_access or bool(
            user_data.get("is_admin") or user_data.get("is_superadmin")
        )
    return kb_main_guard_admin if has_admin_access else kb_main_guard


def get_user_main_keyboard(user_data: dict | None) -> ReplyKeyboardMarkup:
    if user_data and user_data.get("role") == "guard":
        return get_guard_keyboard(user_data)
    return kb_main


# 3. Visitor type selection
kb_pass_types = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚗 Гість на авто"), KeyboardButton(text="🚕 Таксі")],
        [KeyboardButton(text="🛵 Доставка"), KeyboardButton(text="🚶 Пішки")],
        [KeyboardButton(text="❌ Скасувати")]
    ],
    resize_keyboard=True
)

# 4. Cancel button
kb_cancel = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="❌ Скасувати")]],
    resize_keyboard=True
)

# 5. Guard menu
login_url = f"{settings.GUARD_DASHBOARD_URL}/login/"

kb_guard_dashboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚀 Відкрити журнал заявок",
                web_app=WebAppInfo(url=login_url)
            )
        ]
    ],
    resize_keyboard=True
)

kb_parking_guard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🅿️ Відкрити парковку",
                web_app=WebAppInfo(url=f"{login_url}?tab=parking")
            )
        ]
    ],
    resize_keyboard=True
)



# Car search keyboards
class SelectCarCB(CallbackData, prefix="sel_car"):
    plate: str
    mode: str = "entry"


# CAR_MESSAGE keyboards
class ContactOwnerCB(CallbackData, prefix="contact_owner"):
    target_id: int
    plate: str
    timestamp: int


class SendMsgCB(CallbackData, prefix="send_msg"):
    msg_type: str
    target_id: int
    plate: str


class CancelCB(CallbackData, prefix="cancel_msg"):
    target_id: int
    plate: str


class ReplySenderCB(CallbackData, prefix="reply_sender"):
    sender_id: int
    plate: str


class BroadcastActionCB(CallbackData, prefix="broadcast"):
    action: str


class BroadcastDeleteCB(CallbackData, prefix="bcast_del"):
    action: str
    broadcast_id: int


class CarComplaintStartCB(CallbackData, prefix="cmp_start"):
    task_id: str


class CarComplaintActionCB(CallbackData, prefix="cmp_act"):
    action: str


def build_car_complaint_start_keyboard(task_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚨 Повідомити охорону",
                    callback_data=CarComplaintStartCB(task_id=task_id).pack(),
                )
            ]
        ]
    )


def build_car_complaint_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Підтвердити",
                    callback_data=CarComplaintActionCB(action="confirm").pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Скасувати",
                    callback_data=CarComplaintActionCB(action="cancel").pack(),
                ),
            ]
        ]
    )


def build_broadcast_confirm_keyboard(recipients_count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Надіслати ({recipients_count})",
                    callback_data=BroadcastActionCB(action="send").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Змінити текст",
                    callback_data=BroadcastActionCB(action="edit").pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Скасувати",
                    callback_data=BroadcastActionCB(action="cancel").pack(),
                ),
            ],
        ]
    )


def build_broadcast_delete_keyboard(broadcast_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Видалити у всіх",
                    callback_data=BroadcastDeleteCB(action="ask", broadcast_id=broadcast_id).pack(),
                )
            ]
        ]
    )


def build_broadcast_delete_confirm_keyboard(broadcast_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚠️ Так, видалити у всіх",
                    callback_data=BroadcastDeleteCB(action="confirm", broadcast_id=broadcast_id).pack(),
                ),
                InlineKeyboardButton(
                    text="↩️ Скасувати",
                    callback_data=BroadcastDeleteCB(action="cancel", broadcast_id=broadcast_id).pack(),
                ),
            ]
        ]
    )


MESSAGES_MAP = {
    "block": "⚠️ **Увага!** Ваше авто ({plate}) заважає виїхати. Будь ласка, підійдіть до машини.",
    "come": "🚶 Будь ласка, підійдіть до вашого авто ({plate}).",
    "praise": "👍 Сусід передає, що ваше авто ({plate}) дуже круто запарковане! Дякуємо за повагу до інших."
}
