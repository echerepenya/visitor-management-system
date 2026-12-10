import logging

from fastapi import HTTPException
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from src.database import AsyncSessionLocal, get_redis
from src.models.user import User
from src.services.broadcast import (
    ALLOWED_ADMIN_PARSE_MODES,
    ALLOWED_AUDIENCE_GROUPS,
    ALLOWED_AUDIENCE_MODES,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    compute_audience_counts,
    create_and_enqueue_admin_broadcast,
    get_admin_broadcast_candidates,
    resolve_admin_broadcast_recipients,
    validate_telegram_broadcast_text,
)

logger = logging.getLogger(__name__)


def _parse_int_ids(raw_values: list[object]) -> list[int]:
    parsed: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        text = str(raw).strip()
        if text.isdigit():
            val = int(text)
            if val not in seen:
                parsed.append(val)
                seen.add(val)
    return parsed


def _parse_groups(raw_values: list[object]) -> list[str]:
    parsed: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        group = str(raw).strip().lower()
        if group in ALLOWED_AUDIENCE_GROUPS and group not in seen:
            parsed.append(group)
            seen.add(group)
    return parsed


def _format_user_address(user: User) -> str:
    apartment = user.apartment
    if not apartment:
        return ""
    building_name = apartment.building.address if apartment.building else ""
    apt_num = apartment.number or ""
    if building_name and apt_num:
        return f"{building_name}, кв. {apt_num}"
    return building_name or (f"кв. {apt_num}" if apt_num else "")


class BroadcastCreateView(BaseView):
    name = "Створити розсилку"
    icon = "fa-solid fa-paper-plane"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("user", {}).get("is_superadmin"))

    @expose("/broadcast-create", methods=["GET", "POST"])
    async def broadcast_create_page(self, request: Request) -> Response:
        if not self.is_accessible(request):
            return RedirectResponse(url="/admin/login", status_code=302)

        text = ""
        parse_mode = "plain"
        audience_mode = "all"
        selected_groups: list[str] = []
        selected_user_ids: list[int] = []
        validation = None
        recipient_count: int | None = None
        form_errors: list[str] = []

        sent_id_raw = request.query_params.get("sent_id")
        sent_recipients_raw = request.query_params.get("recipients")
        sent_id = int(sent_id_raw) if sent_id_raw and sent_id_raw.isdigit() else None
        sent_recipients = (
            int(sent_recipients_raw) if sent_recipients_raw and sent_recipients_raw.isdigit() else None
        )

        async with AsyncSessionLocal() as session:
            candidates = await get_admin_broadcast_candidates(session)
            audience_counts = compute_audience_counts(candidates)

            if request.method == "POST":
                form = await request.form()
                text = str(form.get("text") or "")
                raw_parse_mode = str(form.get("parse_mode") or "plain").strip().lower()
                parse_mode = raw_parse_mode if raw_parse_mode in ALLOWED_ADMIN_PARSE_MODES else "plain"

                raw_audience_mode = str(form.get("audience_mode") or "all").strip().lower()
                audience_mode = raw_audience_mode if raw_audience_mode in ALLOWED_AUDIENCE_MODES else "all"

                selected_groups = _parse_groups(form.getlist("groups"))
                selected_user_ids = _parse_int_ids(form.getlist("selected_user_ids"))
                action = str(form.get("action") or "validate").strip().lower()

                validation = validate_telegram_broadcast_text(text, parse_mode=parse_mode)
                recipient_ids = await resolve_admin_broadcast_recipients(
                    session,
                    audience_mode=audience_mode,
                    selected_groups=selected_groups,
                    selected_user_ids=selected_user_ids,
                )
                recipient_count = len(recipient_ids)

                form_errors.extend(validation.errors)
                if recipient_count == 0:
                    form_errors.append("Не обрано жодного отримувача з підключеним Telegram.")

                if action == "send" and not form_errors:
                    session_user = request.session.get("user") or {}
                    sender_id = session_user.get("id")
                    sender = await session.get(User, int(sender_id)) if sender_id else None

                    if not sender or sender.is_deleted or not sender.is_superadmin:
                        return RedirectResponse(url="/admin/login", status_code=302)

                    try:
                        redis = await get_redis()
                        broadcast = await create_and_enqueue_admin_broadcast(
                            db=session,
                            redis=redis,
                            sender=sender,
                            text=text,
                            parse_mode=parse_mode,
                            audience_mode=audience_mode,
                            selected_groups=selected_groups,
                            selected_user_ids=selected_user_ids,
                        )
                        return RedirectResponse(
                            url=f"{request.url.path}?sent_id={broadcast.id}&recipients={broadcast.total_recipients}",
                            status_code=303,
                        )
                    except HTTPException as exc:
                        form_errors.append(str(exc.detail))
                    except Exception as exc:
                        logger.error("Failed to create admin broadcast: %s", exc)
                        form_errors.append("Внутрішня помилка при запуску розсилки. Спробуйте пізніше.")

            candidate_items = [
                {
                    "id": user.id,
                    "display_name": user.full_name or user.username or user.phone_number,
                    "phone_number": user.phone_number or "",
                    "username": user.username or "",
                    "address": _format_user_address(user),
                    "role": user.role.value,
                    "is_admin": bool(user.is_admin),
                    "is_superadmin": bool(user.is_superadmin),
                }
                for user in candidates
            ]

        return await self.templates.TemplateResponse(
            request,
            "sqladmin/broadcast_create.html",
            {
                "text": text,
                "parse_mode": parse_mode,
                "audience_mode": audience_mode,
                "selected_groups": set(selected_groups),
                "selected_user_ids": set(selected_user_ids),
                "audience_counts": audience_counts,
                "candidates": candidate_items,
                "validation": validation,
                "recipient_count": recipient_count,
                "form_errors": form_errors,
                "max_length": TELEGRAM_MAX_MESSAGE_LENGTH,
                "sent_id": sent_id,
                "sent_recipients": sent_recipients,
            },
        )

    @expose("/broadcast-create/validate", methods=["POST"])
    async def validate_broadcast_endpoint(self, request: Request) -> Response:
        if not self.is_accessible(request):
            return JSONResponse({"detail": "Superadmin access required"}, status_code=403)

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"detail": "Invalid JSON payload"}, status_code=400)

        text = str(payload.get("text") or "")
        parse_mode = str(payload.get("parse_mode") or "plain").strip().lower()
        audience_mode = str(payload.get("audience_mode") or "all").strip().lower()
        selected_groups = _parse_groups(payload.get("groups") or [])
        selected_user_ids = _parse_int_ids(payload.get("selected_user_ids") or [])

        validation = validate_telegram_broadcast_text(text, parse_mode=parse_mode)

        async with AsyncSessionLocal() as session:
            recipient_ids = await resolve_admin_broadcast_recipients(
                session,
                audience_mode=audience_mode,
                selected_groups=selected_groups,
                selected_user_ids=selected_user_ids,
            )

        errors = list(validation.errors)
        if not recipient_ids:
            errors.append("Не обрано жодного отримувача з підключеним Telegram.")

        return JSONResponse(
            {
                "is_valid": validation.is_valid and len(recipient_ids) > 0,
                "errors": errors,
                "warnings": validation.warnings,
                "utf16_length": validation.utf16_length,
                "max_length": validation.max_length,
                "parse_mode": validation.parse_mode,
                "recipient_count": len(recipient_ids),
            }
        )
