from sqladmin import ModelView
from starlette.requests import Request

from src.helpers.date import datetime_formatter
from src.models.broadcast import BroadcastMessage, BroadcastStatus

STATUS_LABELS = {
    BroadcastStatus.PENDING: "В черзі",
    BroadcastStatus.IN_PROGRESS: "Відправляється",
    BroadcastStatus.COMPLETED: "Завершено",
    BroadcastStatus.FAILED: "Помилка",
}


class BroadcastAdmin(ModelView, model=BroadcastMessage):
    name = "Оголошення"
    name_plural = "Оголошення охорони"
    icon = "fa-solid fa-bullhorn"

    can_create = False
    can_edit = False
    can_delete = False
    can_export = False

    page_size = 50
    page_size_options = [25, 50, 100]

    column_default_sort = ("created_at", True)

    column_list = [
        BroadcastMessage.id,
        BroadcastMessage.created_at,
        BroadcastMessage.sender,
        BroadcastMessage.text,
        BroadcastMessage.status,
        BroadcastMessage.total_recipients,
        BroadcastMessage.sent_count,
        BroadcastMessage.failed_count,
        BroadcastMessage.deleted_count,
        BroadcastMessage.deleted_at,
        BroadcastMessage.deleted_by_user,
    ]

    column_labels = {
        "id": "ID",
        "created_at": "Створено",
        "sender": "Автор",
        "text": "Текст",
        "status": "Статус",
        "total_recipients": "Отримувачів",
        "sent_count": "Доставлено",
        "failed_count": "Помилок",
        "completed_at": "Завершено",
        "deleted_count": "Видалено",
        "delete_failed_count": "Помилок видалення",
        "deleted_at": "Видалено о",
        "deleted_by_user": "Хто видалив",
    }

    column_formatters = {
        "created_at": lambda m, a: datetime_formatter(m.created_at),
        "completed_at": lambda m, a: datetime_formatter(m.completed_at) if m.completed_at else "-",
        "deleted_at": lambda m, a: datetime_formatter(m.deleted_at) if m.deleted_at else "-",
        "status": lambda m, a: STATUS_LABELS.get(m.status, str(m.status)),
        "text": lambda m, a: (m.text[:120] + "…") if m.text and len(m.text) > 120 else m.text,
    }

    column_formatters_detail = {
        "created_at": lambda m, a: datetime_formatter(m.created_at),
        "completed_at": lambda m, a: datetime_formatter(m.completed_at) if m.completed_at else "-",
        "deleted_at": lambda m, a: datetime_formatter(m.deleted_at) if m.deleted_at else "-",
        "status": lambda m, a: STATUS_LABELS.get(m.status, str(m.status)),
    }

    def is_accessible(self, request: Request) -> bool:
        user = request.session.get("user", {})
        return bool(user.get("is_admin") or user.get("is_superadmin"))
