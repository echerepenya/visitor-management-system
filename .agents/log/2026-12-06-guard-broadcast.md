---
title: Розсилка повідомлень охоронцями-адміністраторами через Telegram-бот
date: 2026-12-06
status: wip
related_paths:
  - backend/src/models/broadcast.py
  - backend/src/schemas/broadcast.py
  - backend/src/services/broadcast.py
  - backend/src/routers/telegram.py
  - backend/src/admin/broadcast_admin.py
  - backend/src/admin/broadcast_create_admin.py
  - backend/templates/sqladmin/broadcast_create.html
  - backend/migrations/versions/
  - telegram-bot/src/handlers/broadcast.py
  - telegram-bot/src/handlers/notify.py
  - telegram-bot/src/services/stream_listener.py
  - telegram-bot/src/keyboards.py
  - telegram-bot/src/states.py
---

# Розсилка повідомлень охоронцями-адміністраторами через Telegram-бот

## Background

У системі вже налаштований подієвий канал Backend → Telegram Bot через Redis Stream `vms_stream` ([Принцип зв'язку Backend та Telegram Bot](2026-04-01-backend-bot-communication.md)) і рольова модель користувачів із прапорами `role`, `is_admin`, `is_superadmin` ([Ядро системи: PostgreSQL та SQLAdmin](2026-03-01-core-db-sqladmin.md)).

## Problem

Охорона повинна оперативно інформувати мешканців у боті про роботу пунктів пропуску, технічні обмеження або їх зняття. Потрібен швидкий інструмент для охоронців-адміністраторів прямо в Telegram-боті з аудитом і статистикою доставки.

## Questions & Answers

- **Де створюється та запускається розсилка?** — У Telegram-боті (кнопка `📢 Написати всім мешканцям` в меню охоронця з `is_admin` + команда `/broadcast`).
- **Хто отримувачі?** — Усі активні користувачі бота з `telegram_id IS NOT NULL` і `is_deleted = False` (мешканці + охоронці).
- **Історія та статистика доставки?** — Зберігати в БД (`broadcast_messages`) та оновлювати статус і лічильники `sent_count` / `failed_count`.
- **Формат повідомлення?** — Тільки фіксований префікс `📢 Повідомлення від охорони:` + текст, без окремого поля заголовка.
- **Назва кнопки в меню?** — `📢 Написати всім мешканцям`.
- **Де має бути кнопка видалення розсилки?** — Кнопка `🗑 Видалити у всіх` під звітом про завершення в боті (з 2-кроковим підтвердженням).
- **Хто має право видалити розсилку?** — Будь-який охоронець-адміністратор (`role == guard and is_admin`) або `is_superadmin`.

## Decision

1. **Права доступу**:
   - Джерело істини — backend: `not user.is_deleted and (user.is_superadmin or (user.role == UserRole.GUARD and user.is_admin))`.
   - У боті для охоронця з `is_admin` або `is_superadmin` показуємо розширену клавіатуру з кнопкою `📢 Написати всім мешканцям`; команда `/broadcast` також доступна і перевіряє права через backend незалежно від кешованого FSM-стану.
2. **БД і SQLAdmin**:
   - Таблиця `broadcast_messages` (`BroadcastStatus`: `pending`, `in_progress`, `completed`, `failed`) з `sender_id`, `text`, `total_recipients`, `sent_count`, `failed_count`, `created_at`, `completed_at`.
   - Read-only `BroadcastAdmin` у SQLAdmin для `is_admin` / `is_superadmin`.
3. **API (`backend/src/routers/telegram.py`)**:
   - `POST /api/telegram/broadcast/preview` — перевірка прав і підрахунок отримувачів.
   - `POST /api/telegram/broadcast` — створення запису, лог `broadcast_created` в `UserActivityLog`, публікація події `guard_broadcast` у Redis Stream `vms_stream` (без WebSocket).
   - `PATCH /api/telegram/broadcast/{broadcast_id}/status` — оновлення статусу та лічильників доставки.
4. **Доставка в боті**:
   - ✅ Форматувати в `ParseMode.HTML` з `html.escape(text)` (`📢 <b>Повідомлення від охорони:</b>\n\n{escaped_text}`), щоб спецсимволи Markdown не ламали відправку.
   - ❌ Не виконувати масову розсилку синхронно всередині циклу `listen_redis_stream` — запускати через `asyncio.create_task`, щоб не затримувати сповіщення про перепустки.
   - Rate limit ~20 msg/s (`sleep(0.05)`), обробка `TelegramRetryAfter` (один повтор після паузи) та `TelegramForbiddenError`/`TelegramBadRequest` (інкремент `failed_count`), підсумковий звіт автору.
5. **Видалення розсилки після відправки**:
   - Таблиця `broadcast_deliveries` (`broadcast_id`, `recipient_telegram_id`, `message_id`, `deleted_at`) для збереження доставлених повідомлень; на `broadcast_messages` додаються `delete_requested_at`, `deleted_at`, `deleted_by`, `deleted_count`, `delete_failed_count`.
   - Бот повертає масив доставлених `(recipient_telegram_id, message_id)` у фінальному `PATCH /api/telegram/broadcast/{id}/status`.
   - Під підсумковим звітом (якщо `sent_count > 0`) показується inline-кнопка `🗑 Видалити у всіх` з підтвердженням (`⚠️ Так, видалити у всіх` / `↩️ Скасувати`).
   - `POST /api/telegram/broadcast/{id}/delete` перевіряє права (`can_send_broadcast`), статус, відсутність повторного запуску та 48-годинне обмеження Telegram API, після чого публікує подію `guard_broadcast_delete` у `vms_stream`.
   - Фоновий воркер у боті викликає `bot.delete_message` з rate limit, оновлює `PATCH /api/telegram/broadcast/{id}/delete-status` і надсилає звіт ініціатору видалення.

## Tradeoffs & Alternatives

- **SQLAdmin / Guard Dashboard як UI розсилки** — відхилено користувачем на користь Telegram-бота, бо охоронцю-адміністратору найшвидше написати повідомлення прямо в месенджері.
- **Fire-and-forget без БД** — відхилено: потрібен журнал відправлених оголошень і контроль доставки.

## Implementation Plan

1. Додати модель `BroadcastMessage` і Alembic-міграцію.
2. Реалізувати схеми, сервіс, ендпоінти `/api/telegram/broadcast*` та `BroadcastAdmin`.
3. Реалізувати клавіатури, FSM-хендлер `broadcast.py`, фонову доставку в `notify.py` + `stream_listener.py`.
4. Написати тести backend та bot, прогнати `pytest` і лінтери.

## Verification

- [x] Backend unit/integration тести (`pytest` з Postgres) проходять (44 passed; Alembic `e5b9a2c3d4f6` + `f6c0b3d4e5a7` upgrade/downgrade/upgrade перевірено)
- [x] Bot тести (`pytest`) проходять (22 passed)
- [x] Лінтери / перевірка коду проходять без зауважень (`flake8 --max-line-length=120`)
- [ ] Ручна перевірка сценарію в боті та SQLAdmin

## Implementation Notes

- 2026-12-06: Реалізовано модель `BroadcastMessage`, міграцію `e5b9a2c3d4f6`, сервіс і ендпоінти `/api/telegram/broadcast*`, read-only `BroadcastAdmin`, кнопку `📢 Написати всім мешканцям` + `/broadcast`, FSM-діалог з прев'ю та фонову доставку `guard_broadcast` через `vms_stream`. У `backend/tests/conftest.py` додано опціональну підтримку `TEST_POSTGRES_DSN` для запуску тестів у контейнерному середовищі без зміни дефолтної поведінки.
- 2026-12-06: Додано видалення розсилки після відправки — таблицю `broadcast_deliveries`, поля видалення в `broadcast_messages` (міграція `f6c0b3d4e5a7`), ендпоінти `POST /api/telegram/broadcast/{id}/delete` (з перевіркою 48 год та прав `can_send_broadcast`) і `PATCH /api/telegram/broadcast/{id}/delete-status`, 2-крокове підтвердження під звітом у боті та фоновий воркер `guard_broadcast_delete`.
- 2026-12-10: Додано сторінку створення розсилки в SQLAdmin для суперадміна (`BroadcastCreateView` `/admin/broadcast-create` + `POST /admin/broadcast-create/validate`): вибір отримувачів (`all` / групи `residents`, `guards`, `admins` / частковий вибір користувачів із пошуком), вибір форматування (`plain` або `html`), серверна перевірка валідності для Telegram (ліміт 4096 UTF-16, валідатор тегів/атрибутів/сутностей Telegram HTML) та відправка без префікса охорони через зворотньо сумісні поля `include_guard_prefix=False` і `parse_mode` у події `guard_broadcast` (`vms_stream`).
