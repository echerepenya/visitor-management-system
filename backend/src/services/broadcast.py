from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import html
from html.parser import HTMLParser
import json
import logging

from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette import status

from src.models.apartment import Apartment
from src.models.broadcast import BroadcastDelivery, BroadcastMessage, BroadcastStatus
from src.models.user import User, UserRole
from src.schemas.broadcast import BroadcastDeliveryItem
from src.services.users import log_user_activity

logger = logging.getLogger(__name__)

MAX_BROADCAST_TEXT_LENGTH = 3800
TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_DELETE_WINDOW_HOURS = 48
VMS_STREAM_NAME = "vms_stream"

ALLOWED_ADMIN_PARSE_MODES = frozenset({"plain", "html"})
ALLOWED_AUDIENCE_MODES = frozenset({"all", "groups", "selected"})
ALLOWED_AUDIENCE_GROUPS = frozenset({"residents", "guards", "admins"})

TELEGRAM_ALLOWED_HTML_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "tg-spoiler",
        "span",
        "a",
        "tg-emoji",
        "code",
        "pre",
        "blockquote",
    }
)
HTML_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
ALLOWED_LINK_SCHEMES = ("http://", "https://", "tg://", "mailto:", "tel:")


@dataclass(frozen=True)
class TelegramValidationResult:
    is_valid: bool
    normalized_text: str
    parse_mode: str
    utf16_length: int
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_broadcast_text(raw_text: str) -> str:
    return raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()


def telegram_utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class _TelegramHTMLValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.visible_parts: list[str] = []

    def _add_error(self, message: str) -> None:
        if message not in self.errors:
            self.errors.append(message)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower not in TELEGRAM_ALLOWED_HTML_TAGS:
            if tag_lower in {"br", "p", "div"}:
                self._add_error(
                    f"Тег <{tag_lower}> не підтримується Telegram — використовуйте звичайний перенос рядка."
                )
            else:
                self._add_error(f"Непідтримуваний HTML-тег <{tag_lower}>.")
            if tag_lower not in HTML_VOID_TAGS:
                self.stack.append(tag_lower)
            return

        if "code" in self.stack:
            self._add_error("Всередині тега <code> не можна вкладати інші HTML-теги.")
        elif "pre" in self.stack and tag_lower != "code":
            self._add_error("Всередині тега <pre> дозволено вкладати лише тег <code>.")
        if tag_lower == "a" and "a" in self.stack:
            self._add_error("Не можна вкладати тег <a> всередині іншого <a>.")

        attrs_dict = {key.lower(): value for key, value in attrs}
        allowed_attrs_by_tag: dict[str, set[str]] = {
            "a": {"href"},
            "span": {"class"},
            "tg-emoji": {"emoji-id"},
            "code": {"class"},
            "blockquote": {"expandable"},
        }
        allowed_attrs = allowed_attrs_by_tag.get(tag_lower, set())
        unexpected_attrs = [key for key in attrs_dict if key not in allowed_attrs]
        if unexpected_attrs:
            self._add_error(
                f"Непідтримуваний атрибут '{unexpected_attrs[0]}' у тезі <{tag_lower}>."
            )

        if tag_lower == "a":
            href = (attrs_dict.get("href") or "").strip()
            if not href:
                self._add_error("Тег <a> повинен мати непорожній атрибут href.")
            elif not href.lower().startswith(ALLOWED_LINK_SCHEMES):
                self._add_error(
                    "Посилання у <a href=...> має починатися з https://, http://, tg://, mailto: або tel:."
                )
        elif tag_lower == "span":
            if (attrs_dict.get("class") or "").strip() != "tg-spoiler":
                self._add_error('Тег <span> у Telegram дозволений лише з атрибутом class="tg-spoiler".')
        elif tag_lower == "tg-emoji":
            emoji_id = (attrs_dict.get("emoji-id") or "").strip()
            if not emoji_id or not emoji_id.isdigit():
                self._add_error("Тег <tg-emoji> повинен мати числовий атрибут emoji-id.")

        self.stack.append(tag_lower)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "br":
            self._add_error("Тег <br/> не підтримується Telegram — використовуйте звичайний перенос рядка.")
        else:
            self._add_error(f"Самозакривний тег <{tag_lower}/> не підтримується Telegram.")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if not self.stack:
            self._add_error(f"Зайвий закриваючий тег </{tag_lower}> без відкриваючого.")
            return

        if self.stack[-1] == tag_lower:
            self.stack.pop()
            return

        if tag_lower in self.stack:
            self._add_error(
                f"Неправильний порядок закриття тегів: очікувався </{self.stack[-1]}>, знайдено </{tag_lower}>."
            )
            while self.stack:
                popped = self.stack.pop()
                if popped == tag_lower:
                    break
        else:
            self._add_error(f"Зайвий закриваючий тег </{tag_lower}> без відкриваючого.")

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self._add_error("Неекранований символ '<' у тексті (у режимі HTML використовуйте &lt;).")
        if ">" in data:
            self._add_error("Неекранований символ '>' у тексті (у режимі HTML використовуйте &gt;).")
        if "&" in data:
            self._add_error("Неекранований символ '&' у тексті (у режимі HTML використовуйте &amp;).")
        self.visible_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        raw = f"&{name};"
        decoded = html.unescape(raw)
        if decoded == raw:
            self._add_error(f"Невідома HTML-сутність {raw}.")
            self.visible_parts.append(raw)
            return
        self.visible_parts.append(decoded)

    def handle_charref(self, name: str) -> None:
        raw = f"&#{name};"
        decoded = html.unescape(raw)
        if decoded == raw:
            self._add_error(f"Некоректна числова HTML-сутність {raw}.")
            self.visible_parts.append(raw)
            return
        self.visible_parts.append(decoded)

    def handle_comment(self, data: str) -> None:
        self._add_error("HTML-коментарі не підтримуються Telegram.")

    def finalize(self) -> str:
        self.close()
        for tag in reversed(self.stack):
            self._add_error(f"Незакритий тег <{tag}>.")
        return "".join(self.visible_parts)


def validate_telegram_broadcast_text(text: str, parse_mode: str = "plain") -> TelegramValidationResult:
    normalized_mode = (parse_mode or "plain").strip().lower()
    cleaned = normalize_broadcast_text(text or "")
    errors: list[str] = []
    warnings: list[str] = []

    if normalized_mode not in ALLOWED_ADMIN_PARSE_MODES:
        errors.append("Непідтримуваний режим форматування. Оберіть «Звичайний текст» або «Telegram HTML».")
        return TelegramValidationResult(
            is_valid=False,
            normalized_text=cleaned,
            parse_mode="plain",
            utf16_length=telegram_utf16_length(cleaned),
            errors=errors,
            warnings=warnings,
        )

    if not cleaned:
        errors.append("Текст повідомлення не може бути порожнім.")
        return TelegramValidationResult(
            is_valid=False,
            normalized_text=cleaned,
            parse_mode=normalized_mode,
            utf16_length=0,
            errors=errors,
            warnings=warnings,
        )

    if normalized_mode == "plain":
        utf16_len = telegram_utf16_length(cleaned)
        if utf16_len > TELEGRAM_MAX_MESSAGE_LENGTH:
            errors.append(
                f"Текст перевищує ліміт Telegram: {utf16_len} / {TELEGRAM_MAX_MESSAGE_LENGTH} символів."
            )
        return TelegramValidationResult(
            is_valid=not errors,
            normalized_text=cleaned,
            parse_mode=normalized_mode,
            utf16_length=utf16_len,
            errors=errors,
            warnings=warnings,
        )

    parser = _TelegramHTMLValidator()
    parser.feed(cleaned)
    visible_text = parser.finalize()
    errors.extend(parser.errors)

    visible_utf16_len = telegram_utf16_length(visible_text)
    if not visible_text.strip():
        errors.append("Після розбору HTML-тегів текст повідомлення порожній.")
    elif visible_utf16_len > TELEGRAM_MAX_MESSAGE_LENGTH:
        errors.append(
            f"Довжина повідомлення перевищує ліміт Telegram: "
            f"{visible_utf16_len} / {TELEGRAM_MAX_MESSAGE_LENGTH} символів."
        )

    return TelegramValidationResult(
        is_valid=not errors,
        normalized_text=cleaned,
        parse_mode=normalized_mode,
        utf16_length=visible_utf16_len,
        errors=errors,
        warnings=warnings,
    )


def can_send_broadcast(user: User | None) -> bool:
    if not user or user.is_deleted:
        return False
    return bool(user.is_superadmin) or (user.role == UserRole.GUARD and bool(user.is_admin))


async def get_authorized_broadcast_sender(db: AsyncSession, telegram_id: int) -> User:
    stmt = select(User).where(User.telegram_id == telegram_id)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not can_send_broadcast(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Guard admin access required",
        )
    return user


async def count_broadcast_recipients(db: AsyncSession) -> int:
    stmt = select(func.count(User.id)).where(
        User.is_deleted.is_(False),
        User.telegram_id.is_not(None),
    )
    count = await db.scalar(stmt)
    return int(count or 0)


async def get_broadcast_recipient_telegram_ids(db: AsyncSession) -> list[int]:
    stmt = (
        select(User.telegram_id)
        .where(
            User.is_deleted.is_(False),
            User.telegram_id.is_not(None),
        )
        .order_by(User.id)
    )
    result = await db.execute(stmt)
    raw_ids = result.scalars().all()
    return list(dict.fromkeys(int(tg_id) for tg_id in raw_ids if tg_id is not None))


async def create_and_enqueue_broadcast(
    *,
    db: AsyncSession,
    redis: Redis,
    sender: User,
    text: str,
) -> BroadcastMessage:
    cleaned_text = text.strip()
    if not cleaned_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Broadcast text cannot be empty",
        )
    if len(cleaned_text) > MAX_BROADCAST_TEXT_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Broadcast text exceeds {MAX_BROADCAST_TEXT_LENGTH} characters",
        )

    recipient_ids = await get_broadcast_recipient_telegram_ids(db)
    now = datetime.now(timezone.utc)

    broadcast = BroadcastMessage(
        sender_id=sender.id,
        text=cleaned_text,
        status=BroadcastStatus.PENDING if recipient_ids else BroadcastStatus.COMPLETED,
        total_recipients=len(recipient_ids),
        sent_count=0,
        failed_count=0,
        completed_at=None if recipient_ids else now,
    )
    db.add(broadcast)
    await db.commit()
    await db.refresh(broadcast)

    if recipient_ids:
        event_data = {
            "event": "guard_broadcast",
            "broadcast_id": broadcast.id,
            "sender_telegram_id": sender.telegram_id,
            "text": broadcast.text,
            "recipient_telegram_ids": recipient_ids,
        }
        try:
            await redis.xadd(VMS_STREAM_NAME, {"payload": json.dumps(event_data)})
        except Exception as exc:
            logger.error("Failed to enqueue broadcast %s to Redis stream: %s", broadcast.id, exc)
            broadcast.status = BroadcastStatus.FAILED
            broadcast.completed_at = datetime.now(timezone.utc)
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Failed to enqueue broadcast delivery",
            ) from exc

    await log_user_activity(
        db,
        sender.id,
        "broadcast_created",
        {
            "broadcast_id": broadcast.id,
            "total_recipients": broadcast.total_recipients,
        },
    )

    return broadcast


async def update_broadcast_status(
    *,
    db: AsyncSession,
    broadcast_id: int,
    status_value: BroadcastStatus,
    sent_count: int,
    failed_count: int,
    deliveries: list[BroadcastDeliveryItem] | None = None,
) -> BroadcastMessage:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broadcast not found",
        )

    broadcast.status = status_value
    broadcast.sent_count = sent_count
    broadcast.failed_count = failed_count
    if status_value in (BroadcastStatus.COMPLETED, BroadcastStatus.FAILED):
        broadcast.completed_at = datetime.now(timezone.utc)

    if deliveries:
        rows = [
            {
                "broadcast_id": broadcast_id,
                "recipient_telegram_id": item.recipient_telegram_id,
                "message_id": item.message_id,
            }
            for item in deliveries
        ]
        stmt = (
            pg_insert(BroadcastDelivery)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_broadcast_deliveries_broadcast_recipient")
        )
        await db.execute(stmt)

    await db.commit()
    await db.refresh(broadcast)
    return broadcast


async def request_broadcast_deletion(
    *,
    db: AsyncSession,
    redis: Redis,
    broadcast_id: int,
    requester: User,
) -> tuple[BroadcastMessage, int]:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Розсилку не знайдено.",
        )

    if broadcast.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Розсилку вже видалено.",
        )

    if broadcast.delete_requested_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Видалення розсилки вже виконується.",
        )

    if broadcast.status in (BroadcastStatus.PENDING, BroadcastStatus.IN_PROGRESS):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Дочекайтесь завершення розсилки перед видаленням.",
        )

    now = datetime.now(timezone.utc)
    created_at = broadcast.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if now - created_at >= timedelta(hours=TELEGRAM_DELETE_WINDOW_HOURS):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Минуло більше 48 годин — Telegram не дозволяє видаляти ці повідомлення.",
            )

    deliveries_stmt = (
        select(BroadcastDelivery)
        .where(
            BroadcastDelivery.broadcast_id == broadcast_id,
            BroadcastDelivery.deleted_at.is_(None),
        )
        .order_by(BroadcastDelivery.id)
    )
    deliveries = list((await db.execute(deliveries_stmt)).scalars().all())

    broadcast.delete_requested_at = now
    broadcast.deleted_by = requester.id

    if not deliveries:
        broadcast.deleted_at = now
        broadcast.deleted_count = 0
        broadcast.delete_failed_count = 0
        await db.commit()
        await db.refresh(broadcast)
        await log_user_activity(
            db,
            requester.id,
            "broadcast_delete_requested",
            {"broadcast_id": broadcast.id, "total_to_delete": 0},
        )
        return broadcast, 0

    await db.commit()

    event_data = {
        "event": "guard_broadcast_delete",
        "broadcast_id": broadcast.id,
        "requester_telegram_id": requester.telegram_id,
        "deliveries": [
            {
                "chat_id": item.recipient_telegram_id,
                "message_id": item.message_id,
            }
            for item in deliveries
        ],
    }

    try:
        await redis.xadd(VMS_STREAM_NAME, {"payload": json.dumps(event_data)})
    except Exception as exc:
        logger.error("Failed to enqueue broadcast %s deletion to Redis stream: %s", broadcast.id, exc)
        broadcast.delete_requested_at = None
        broadcast.deleted_by = None
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue broadcast deletion",
        ) from exc

    await log_user_activity(
        db,
        requester.id,
        "broadcast_delete_requested",
        {"broadcast_id": broadcast.id, "total_to_delete": len(deliveries)},
    )
    await db.refresh(broadcast)
    return broadcast, len(deliveries)


async def update_broadcast_delete_status(
    *,
    db: AsyncSession,
    broadcast_id: int,
    deleted_count: int,
    delete_failed_count: int,
    deleted_recipient_ids: list[int],
) -> BroadcastMessage:
    broadcast = await db.get(BroadcastMessage, broadcast_id)
    if not broadcast:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Broadcast not found",
        )

    now = datetime.now(timezone.utc)
    broadcast.deleted_count = deleted_count
    broadcast.delete_failed_count = delete_failed_count
    broadcast.deleted_at = now

    if deleted_recipient_ids:
        await db.execute(
            update(BroadcastDelivery)
            .where(
                BroadcastDelivery.broadcast_id == broadcast_id,
                BroadcastDelivery.recipient_telegram_id.in_(deleted_recipient_ids),
            )
            .values(deleted_at=now)
        )

    await db.commit()
    await db.refresh(broadcast)
    return broadcast


async def get_admin_broadcast_candidates(db: AsyncSession) -> list[User]:
    stmt = (
        select(User)
        .options(selectinload(User.apartment).selectinload(Apartment.building))
        .where(
            User.is_deleted.is_(False),
            User.telegram_id.is_not(None),
        )
        .order_by(User.role.asc(), User.full_name.asc(), User.username.asc(), User.id.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


def compute_audience_counts(candidates: list[User]) -> dict[str, int]:
    all_ids: set[int] = set()
    resident_ids: set[int] = set()
    guard_ids: set[int] = set()
    admin_ids: set[int] = set()

    for user in candidates:
        if user.telegram_id is None:
            continue
        tg_id = int(user.telegram_id)
        all_ids.add(tg_id)
        if user.role == UserRole.RESIDENT:
            resident_ids.add(tg_id)
        elif user.role == UserRole.GUARD:
            guard_ids.add(tg_id)
        if user.is_admin or user.is_superadmin:
            admin_ids.add(tg_id)

    return {
        "all": len(all_ids),
        "residents": len(resident_ids),
        "guards": len(guard_ids),
        "admins": len(admin_ids),
    }


async def resolve_admin_broadcast_recipients(
    db: AsyncSession,
    *,
    audience_mode: str,
    selected_groups: list[str] | None = None,
    selected_user_ids: list[int] | None = None,
) -> list[int]:
    mode = (audience_mode or "").strip().lower()
    if mode not in ALLOWED_AUDIENCE_MODES:
        return []

    base_stmt = select(User.telegram_id).where(
        User.is_deleted.is_(False),
        User.telegram_id.is_not(None),
    )

    if mode == "all":
        stmt = base_stmt.order_by(User.id)
    elif mode == "groups":
        valid_groups = [g for g in (selected_groups or []) if g in ALLOWED_AUDIENCE_GROUPS]
        if not valid_groups:
            return []
        conditions = []
        if "residents" in valid_groups:
            conditions.append(User.role == UserRole.RESIDENT)
        if "guards" in valid_groups:
            conditions.append(User.role == UserRole.GUARD)
        if "admins" in valid_groups:
            conditions.append(or_(User.is_admin.is_(True), User.is_superadmin.is_(True)))
        stmt = base_stmt.where(or_(*conditions)).order_by(User.id)
    else:
        clean_user_ids = list(dict.fromkeys(int(uid) for uid in (selected_user_ids or []) if isinstance(uid, int)))
        if not clean_user_ids:
            return []
        stmt = base_stmt.where(User.id.in_(clean_user_ids)).order_by(User.id)

    result = await db.execute(stmt)
    raw_ids = result.scalars().all()
    return list(dict.fromkeys(int(tg_id) for tg_id in raw_ids if tg_id is not None))


async def create_and_enqueue_admin_broadcast(
    *,
    db: AsyncSession,
    redis: Redis,
    sender: User,
    text: str,
    parse_mode: str = "plain",
    audience_mode: str = "all",
    selected_groups: list[str] | None = None,
    selected_user_ids: list[int] | None = None,
) -> BroadcastMessage:
    validation = validate_telegram_broadcast_text(text, parse_mode=parse_mode)
    if not validation.is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="; ".join(validation.errors),
        )

    recipient_ids = await resolve_admin_broadcast_recipients(
        db,
        audience_mode=audience_mode,
        selected_groups=selected_groups,
        selected_user_ids=selected_user_ids,
    )
    if not recipient_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Не обрано жодного отримувача з підключеним Telegram.",
        )

    broadcast = BroadcastMessage(
        sender_id=sender.id,
        text=validation.normalized_text,
        status=BroadcastStatus.PENDING,
        total_recipients=len(recipient_ids),
        sent_count=0,
        failed_count=0,
        completed_at=None,
    )
    db.add(broadcast)
    await db.commit()
    await db.refresh(broadcast)

    event_data = {
        "event": "guard_broadcast",
        "broadcast_id": broadcast.id,
        "sender_telegram_id": sender.telegram_id,
        "text": broadcast.text,
        "recipient_telegram_ids": recipient_ids,
        "include_guard_prefix": False,
        "parse_mode": validation.parse_mode,
    }
    try:
        await redis.xadd(VMS_STREAM_NAME, {"payload": json.dumps(event_data)})
    except Exception as exc:
        logger.error("Failed to enqueue admin broadcast %s to Redis stream: %s", broadcast.id, exc)
        broadcast.status = BroadcastStatus.FAILED
        broadcast.completed_at = datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Не вдалося поставити розсилку в чергу доставки (помилка Redis).",
        ) from exc

    await log_user_activity(
        db,
        sender.id,
        "broadcast_created",
        {
            "broadcast_id": broadcast.id,
            "total_recipients": broadcast.total_recipients,
            "source": "admin",
            "audience_mode": audience_mode,
            "parse_mode": validation.parse_mode,
        },
    )

    return broadcast
