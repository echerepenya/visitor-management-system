from sqladmin import BaseView, expose
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from src.database import AsyncSessionLocal
from src.models.system_settings import SystemSettings
from src.models.user import User, UserRole


async def get_complaint_recipient_candidates(session: AsyncSession) -> list[User]:
    stmt = (
        select(User)
        .where(
            User.is_deleted.is_(False),
            or_(
                User.role == UserRole.GUARD,
                User.is_admin.is_(True),
                User.is_superadmin.is_(True),
            ),
        )
        .order_by(User.role.asc(), User.full_name.asc(), User.username.asc(), User.id.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


def filter_valid_recipient_ids(raw_values: list[str], candidates: list[User]) -> list[int]:
    allowed_ids = {candidate.id for candidate in candidates}
    selected: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.isdigit():
            continue
        user_id = int(raw)
        if user_id in allowed_ids and user_id not in seen:
            selected.append(user_id)
            seen.add(user_id)
    return selected


class SettingsView(BaseView):
    name = "Налаштування"
    icon = "fa-solid fa-cog"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("user", {}).get("is_superadmin"))

    @expose("/settings", methods=["GET", "POST"])
    async def settings_page(self, request: Request) -> Response:
        if not self.is_accessible(request):
            return RedirectResponse(url="/admin/login", status_code=302)

        async with AsyncSessionLocal() as session:
            settings_row = await self._get_settings(session)
            candidates = await get_complaint_recipient_candidates(session)

            if request.method == "POST":
                form = await request.form()
                guest_parking_spots = int(form.get("guest_parking_spots", 11))
                guest_parking_post_id = form.get("guest_parking_post_id")

                settings_row.guest_parking_spots = guest_parking_spots
                if guest_parking_post_id and guest_parking_post_id.isdigit():
                    settings_row.guest_parking_post_id = int(guest_parking_post_id)
                else:
                    settings_row.guest_parking_post_id = None

                raw_recipient_ids = [str(v) for v in form.getlist("complaint_recipient_ids")]
                settings_row.complaint_recipient_ids = filter_valid_recipient_ids(
                    raw_recipient_ids,
                    candidates,
                )

                await session.commit()
                return RedirectResponse(url=request.url.path, status_code=302)

            guards = await self._get_guards(session)
            selected_complaint_recipient_ids = set(settings_row.complaint_recipient_ids or [])

        return await self.templates.TemplateResponse(
            request,
            "sqladmin/settings.html",
            {
                "settings": settings_row,
                "guards": guards,
                "complaint_candidates": candidates,
                "selected_complaint_recipient_ids": selected_complaint_recipient_ids,
            },
        )

    async def _get_settings(self, session: AsyncSession) -> SystemSettings:
        stmt = select(SystemSettings).where(SystemSettings.id == 1)
        result = await session.execute(stmt)
        settings_row = result.scalars().first()
        if not settings_row:
            settings_row = SystemSettings(id=1)
            session.add(settings_row)
            await session.commit()
            await session.refresh(settings_row)
        return settings_row

    async def _get_guards(self, session: AsyncSession):
        stmt = select(User).where(User.role == UserRole.GUARD, User.is_deleted.is_(False))
        result = await session.execute(stmt)
        return result.scalars().all()
