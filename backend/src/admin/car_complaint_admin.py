import logging

from markupsafe import Markup, escape
from sqladmin import ModelView
from sqlalchemy.orm import selectinload
from starlette.requests import Request

from src.config import settings
from src.helpers.date import datetime_formatter
from src.models.apartment import Apartment
from src.models.car_complaint import CarComplaint, CarComplaintReport
from src.models.user import User
from src.services.audit_mixin import AuditMixin
from src.services.s3 import get_s3_client

logger = logging.getLogger(__name__)


def format_resident_info(user: User | None) -> str:
    if not user:
        return "-"

    parts: list[str] = []
    if user.full_name:
        parts.append(user.full_name)
    if user.phone_number:
        parts.append(f"({user.phone_number})" if parts else user.phone_number)

    if user.apartment and user.apartment.building:
        parts.append(f"— {user.apartment.building.address}, кв. {user.apartment.number}")
    elif user.apartment:
        parts.append(f"— кв. {user.apartment.number}")

    return " ".join(parts) if parts else f"ID {user.id}"


def format_complaint_photo(complaint: CarComplaint, *, full: bool = False) -> Markup | str:
    if not complaint.s3_key:
        return "-"

    try:
        url = get_s3_client().generate_presigned_url(
            complaint.s3_key,
            expires_in=settings.CAR_COMPLAINT_PRESIGNED_URL_EXPIRES_SECONDS,
            bucket=complaint.s3_bucket or None,
        )
    except Exception as exc:
        logger.warning("Could not generate presigned URL for complaint #%s: %s", complaint.id, exc)
        return str(complaint.s3_key)

    safe_url = escape(url)
    safe_plate = escape(complaint.plate_number or "")

    if full:
        return Markup(
            f'<div>'
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">'
            f'<img src="{safe_url}" alt="Фото {safe_plate}" '
            f'style="max-width:640px; max-height:480px; width:100%; object-fit:contain; '
            f'border-radius:6px; border:1px solid #d0d7de; display:block; margin-bottom:6px;" />'
            f'</a>'
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">Відкрити фото у новій вкладці</a>'
            f'</div>'
        )

    return Markup(
        f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" title="Відкрити фото">'
        f'<img src="{safe_url}" alt="Фото {safe_plate}" loading="lazy" '
        f'style="max-height:72px; max-width:110px; object-fit:cover; border-radius:4px; border:1px solid #d0d7de;" />'
        f'</a>'
    )


def format_complaint_reports(complaint: CarComplaint) -> Markup | str:
    reports = getattr(complaint, "reports", None) or []
    if not reports:
        return "-"

    items: list[str] = []
    for rep in reports:
        ts = escape(datetime_formatter(rep.created_at))
        who = escape(format_resident_info(rep.user))
        items.append(f"<li><b>{ts}</b> — {who}</li>")
    return Markup(f'<ul style="margin:0; padding-left:18px;">{"".join(items)}</ul>')


def format_short_text(value: str | None, limit: int = 100) -> str:
    if not value:
        return "-"
    return (value[:limit] + "…") if len(value) > limit else value


class CarComplaintAdmin(AuditMixin, ModelView, model=CarComplaint):
    name = "Незареєстроване авто"
    name_plural = "Незареєстровані авто"
    icon = "fa-solid fa-triangle-exclamation"

    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    can_view_details = True

    page_size = 50
    page_size_options = [25, 50, 100]

    column_default_sort = ("created_at", True)

    column_list = [
        CarComplaint.id,
        CarComplaint.created_at,
        CarComplaint.s3_key,
        CarComplaint.plate_number,
        CarComplaint.reporter,
        CarComplaint.reports_count,
        CarComplaint.last_reported_at,
        CarComplaint.admin_note,
    ]

    column_details_list = [
        CarComplaint.id,
        CarComplaint.created_at,
        CarComplaint.plate_number,
        CarComplaint.s3_key,
        CarComplaint.reporter,
        CarComplaint.reports_count,
        CarComplaint.last_reported_at,
        CarComplaint.reports,
        CarComplaint.admin_note,
        CarComplaint.updated_at,
    ]

    form_columns = [CarComplaint.admin_note]

    column_searchable_list = [
        CarComplaint.plate_number,
        CarComplaint.admin_note,
        "reporter.phone_number",
        "reporter.full_name",
    ]

    column_labels = {
        "id": "ID",
        "created_at": "Створено",
        "s3_key": "Фото",
        "plate_number": "Номер авто",
        "reporter": "Мешканець",
        "reports_count": "Звернень",
        "last_reported_at": "Останнє звернення",
        "reports": "Додаткові звернення",
        "admin_note": "Нотатка адміна",
        "updated_at": "Оновлено",
    }

    column_formatters = {
        "created_at": lambda m, a: datetime_formatter(m.created_at),
        "last_reported_at": lambda m, a: datetime_formatter(m.last_reported_at),
        "s3_key": lambda m, a: format_complaint_photo(m, full=False),
        "reporter": lambda m, a: format_resident_info(m.reporter),
        "admin_note": lambda m, a: format_short_text(m.admin_note, limit=100),
    }

    column_formatters_detail = {
        "created_at": lambda m, a: datetime_formatter(m.created_at),
        "last_reported_at": lambda m, a: datetime_formatter(m.last_reported_at),
        "updated_at": lambda m, a: datetime_formatter(m.updated_at) if m.updated_at else "-",
        "s3_key": lambda m, a: format_complaint_photo(m, full=True),
        "reporter": lambda m, a: format_resident_info(m.reporter),
        "admin_note": lambda m, a: m.admin_note or "-",
        "reports": lambda m, a: format_complaint_reports(m),
    }

    def list_query(self, request: Request):
        query = super().list_query(request)
        return query.options(
            selectinload(CarComplaint.reporter)
            .selectinload(User.apartment)
            .selectinload(Apartment.building)
        )

    def details_query(self, request: Request):
        query = super().details_query(request)
        return query.options(
            selectinload(CarComplaint.reporter)
            .selectinload(User.apartment)
            .selectinload(Apartment.building),
            selectinload(CarComplaint.reports)
            .selectinload(CarComplaintReport.user)
            .selectinload(User.apartment)
            .selectinload(Apartment.building),
        )

    def is_accessible(self, request: Request) -> bool:
        user = request.session.get("user", {})
        return bool(user.get("is_admin") or user.get("is_superadmin"))
