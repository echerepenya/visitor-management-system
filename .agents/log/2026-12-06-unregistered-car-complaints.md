---
title: Скарги охороні на незареєстровані авто за фото
date: 2026-12-06
status: wip
related_paths:
  - backend/src/config.py
  - backend/src/models/car_complaint.py
  - backend/src/models/__init__.py
  - backend/migrations/versions/
  - backend/src/schemas/car_complaint.py
  - backend/src/services/car_complaints.py
  - backend/src/services/car_photo_recognition/complaint_eligibility.py
  - backend/src/services/car_photo_recognition/orchestrator.py
  - backend/src/services/s3.py
  - backend/src/routers/telegram.py
  - backend/src/admin/car_complaint_admin.py
  - backend/src/admin/settings_admin.py
  - backend/src/models/system_settings.py
  - backend/templates/sqladmin/settings.html
  - backend/src/main.py
  - telegram-bot/src/states.py
  - telegram-bot/src/keyboards.py
  - telegram-bot/src/handlers/car_complaint.py
  - telegram-bot/src/handlers/notify.py
  - telegram-bot/src/services/stream_listener.py
  - telegram-bot/src/main.py
---

# Скарги охороні на незареєстровані авто за фото

## Background

У системі вже працює розпізнавання номерів за фото через `vms-ml-worker` ([Інтеграція vms-ml-worker та розпізнавання номерів за фото](./2026-11-27-ml-worker-plate-recognition.md)), зв'язок Backend → Bot через Redis Stream `vms_stream` ([Принцип зв'язку Backend та Telegram Bot](./2026-04-01-backend-bot-communication.md)) та веб-дашборд охорони ([Дашборд Охорони](./2026-03-03-guard-dashboard.md)).

Поточний пайплайн розпізнавання створювався як фундамент для сценарію скарги на стороннє/незареєстроване авто на території ЖК: мешканець фотографує авто → бот перевіряє номер по базі → якщо авто не знайдено, з'являється inline-кнопка **«Повідомити охорону»**.

## Problem

1. Скаргу не можна створювати без фото та без підтвердження, що на фото справді присутнє проблемне авто.
2. Охороні критично важливо бачити на фото **де саме стоїть автомобіль** (контекст паркування/оточення). Фото, де номер займає весь екран або сфотографовано лише бампер впритул, придатні для пошуку номера в базі, але непридатні як доказ для скарги.
3. Сирі фото пошуку лежать в S3 під `car-recognition/` із коротким Lifecycle TTL, тому фото прикріпленої скарги потребує окремого постійного зберігання (`claims/`).

## Questions & Answers

### Вирішені питання

1. **Чи обмежувати фото крупного номера для пошуку, чи тільки для скарг?**
   - Відповідь: Обмеження діє **тільки на можливість створити скаргу**. Пошук авто по фото номера крупним планом залишається доступним без змін.
2. **Що робити в боті, якщо авто не знайдено в базі, але фото занадто близьке (не видно оточення)?**
   - Відповідь: **Не показувати кнопку створення скарги** та додати до відповіді текстову підказку перефотографувати авто трохи здалеку / з іншого ракурсу, щоб було видно все авто й місце паркування.

3. **Де відображаються скарги та чи потрібні додаткові сповіщення охороні?**
   - Відповідь (оновлено): Розділ в **SQLAdmin (`/admin`)** у зворотній хронології з фото через S3 presigned URL + **Telegram-сповіщення про нові скарги** (фото + підпис із фолбеком на текст) для керованого списку отримувачів (`SystemSettings.complaint_recipient_ids`), який налаштовується в `/admin/settings` серед активних адмінів та охоронців. Підтвердження від інших мешканців (протягом cooldown) не шлють додаткових пушів, лише інкрементують `reports_count`.
4. **При яких результатах пошуку дозволяти скаргу?**
   - Відповідь: **Тільки коли авто взагалі відсутнє в базі мешканців та в усій історії заявок (`found == False`)** — згідно з `lookup_car_search_card`.
5. **Чи потрібен коментар від мешканця перед відправкою скарги?**
   - Відповідь (оновлено): **Без коментаря** — після натискання «Повідомити охорону» одразу показується крок підтвердження («✅ Підтвердити» / «❌ Скасувати»).
6. **Чи потрібні статуси обробки скарги?**
   - Відповідь: **Без воркфлоу статусів** — журнал інформувань (фото, номер, хто подав, час, кількість звернень) + опціональне поле нотатки адміна (`admin_note`), яке можна редагувати в SQLAdmin.
7. **Як обмежувати повторні скарги на одне й те саме авто та спам?**
   - Відповідь (оновлено): **Глобальний cooldown по номеру авто (дефолт 48 год / `2880` хв)** — з урахуванням того, що гості можуть залишатися з ночівлею або на кілька днів: повторне звернення від *іншого* мешканця збільшує `reports_count` (через `car_complaint_reports`, 1 підтвердження на мешканця) без створення дубля; мешканцю відповідаємо «Охорону вже повідомлено о HH:MM» (або «DD.MM о HH:MM», якщо скарга за попередній день). Плюс **1 task = max 1 скарга** (`UNIQUE(recognition_task_id)`) та **пер-юзер рейт-ліміт** (дефолт 5 скарг/год, 10 скарг/добу).

## Decision

### 1. Валідація придатності фото для скарги (`complaint_eligibility.py`) — реалізовано як підготовка

Перевірка виконується **повністю на backend** із вже наявного `CarPhotoRecognitionCallbackPayload` або збереженого `CarPhotoRecognitionTask.result_payload` (контракт `vms-ml-worker` не змінюється).

Точка входу: `evaluate_complaint_photo_eligibility(payload, *, plate=None)` у `backend/src/services/car_photo_recognition/complaint_eligibility.py`.

Повертає `ComplaintPhotoEligibility(is_eligible, reason, hint_text, metrics)`:

- ✅ **Умова 1 — реальне авто в кадрі:** у `detections` є щонайменше один бокс із `label ∈ {"vehicle", "car", "truck", "bus", "motorcycle"}` (недостатньо самого `has_vehicle=True` від розпізнаного номера). Інакше → `NO_VEHICLE_DETECTED`.
- ✅ **Умова 2 — номер не «на весь екран»:**
  - `plate_width_ratio = plate_w / img_w <= CAR_RECOGNITION_COMPLAINT_MAX_PLATE_WIDTH_RATIO` (дефолт `0.35`);
  - `plate_area_ratio = plate_area / img_area <= CAR_RECOGNITION_COMPLAINT_MAX_PLATE_AREA_RATIO` (дефолт `0.04`).
  - Інакше → `PLATE_TOO_LARGE`.
- ✅ **Умова 3 — номер належить авто в кадрі:** центр `plate.bbox` потрапляє в межі боксу авто (з допуском `5%` від розмірів авто на похибку детектора). Якщо кілька боксів авто перекриваються — обирається найменший охоплюючий бокс. Якщо жоден не підходить → `PLATE_NOT_ON_VEHICLE`.
- ✅ **Умова 4 — є контекст/оточення навколо авто:**
  - `vehicle_area_ratio = vehicle_area / img_area <= CAR_RECOGNITION_COMPLAINT_MAX_VEHICLE_AREA_RATIO` (дефолт `0.75`, залишається мінімум ~25% фону).
  - Інакше → `VEHICLE_TOO_CLOSE`.
- ✅ **Підказка користувачу:** при `is_eligible == False` хелпер повертає готовий текст `hint_text` українською (перефотографувати здалеку / з іншого ракурсу).

Орієнтири за реальними тестовими фото (`car1`–`car8`):
- Загальний план з контекстом: `plate_width_ratio` `0.04–0.09`, `plate_area_ratio` `0.001–0.007`, `vehicle_area_ratio` `0.07–0.21`.
- Близьке фото цілого авто (контекст ще видно): `plate_width_ratio` `0.20–0.24`, `plate_area_ratio` `0.012`, `vehicle_area_ratio` `0.45–0.55`.

### 2. Потік даних (Backend ↔ Bot ↔ S3 ↔ SQLAdmin)

```mermaid
sequenceDiagram
    participant R as Мешканець (Bot)
    participant B as Backend (FastAPI)
    participant S3 as OCI S3
    participant A as SQLAdmin (/admin)

    R->>B: POST /api/telegram/car-photo-recognition
    Note over B: ML Worker → callback → БД пошук (found=False)
    B->>B: evaluate_complaint_photo_eligibility(payload)
    alt is_eligible == True
        B-->>R: vms_stream (complaint_eligible=True, task_id)
        Note over R: Картка «Авто не знайдено» + кнопка «🚨 Повідомити охорону»
        R->>B: POST /api/telegram/car-complaints/preview {telegram_id, task_id}
        Note over R: Підтвердження («✅ Підтвердити» / «❌ Скасувати»)
        R->>B: POST /api/telegram/car-complaints {telegram_id, task_id}
        B->>B: Повторна валідація + rate limit + pg_advisory_xact_lock + cooldown по номеру
        alt Немає активної скарги за 48 год
            B->>S3: CopyObject car-recognition/... → claims/YYYY/MM/<id>.jpg
            Note over B: Збереження CarComplaint (reports_count=1)
        else Активна скарга вже існує
            Note over B: Якщо інший мешканець → CarComplaintReport + reports_count++
        end
        A->>S3: Presigned URL для перегляду фото у списку/деталях
    else is_eligible == False
        B-->>R: vms_stream (complaint_eligible=False, complaint_hint=hint_text)
        Note over R: Картка «Авто не знайдено» + підказка про інший ракурс (без кнопки)
    end
```

### 3. Ключові інваріанти безпеки, антиспаму й консистентності

- ✅ **Подвійна перевірка (UI + Server):** `orchestrator.py` передає `complaint_eligible` + `complaint_hint` у `vms_stream` лише для рендеру кнопки/підказки, але обидва ендпоінти (`/preview` і створення скарги) **обов'язково повторно** викликають `evaluate_complaint_photo_eligibility(task.result_payload)` та `lookup_car_search_card`, перевіряють `task.user_id == user.id`, статус `COMPLETED` і свіжість `task.created_at` (≤ `CAR_COMPLAINT_TASK_MAX_AGE_MINUTES`, дефолт `15` хв).
- ✅ **1 task = max 1 скарга / підтвердження:** `UNIQUE(recognition_task_id)` на `car_complaints` і `car_complaint_reports` + явна перевірка у сервісі.
- ✅ **Антиспам повторних скарг по номеру авто:** глобальний cooldown `CAR_COMPLAINT_PLATE_COOLDOWN_MINUTES` (дефолт `2880` хв / 48 год) з транзакційним `pg_advisory_xact_lock(hashtext('car_complaint:' || plate))` для захисту від race condition. Повторне звернення іншого мешканця додає запис у `car_complaint_reports` (з `UNIQUE(complaint_id, user_id)`) і інкрементує `reports_count` без створення дубля та без копіювання зайвого фото в S3.
- ✅ **Пер-юзер рейт-ліміт (sliding window по БД):** `CAR_COMPLAINT_RATE_LIMIT_MAX_PER_HOUR` (дефолт `5`) і `CAR_COMPLAINT_RATE_LIMIT_MAX_PER_DAY` (дефолт `10`), рахується по створених користувачем `CarComplaint` (переживає рестарт Redis, не згорає при відкатах або дедуплікації).
- ✅ **Ізольоване зберігання фото скарг в S3:** при створенні скарги фото копіюється в `claims/YYYY/MM/<complaint_id>.jpg` до фінального `commit()`, щоб Lifecycle-правило автовидалення `car-recognition/` не знищило докази.
- ✅ **SQLAdmin без воркфлоу статусів:** зворотна хронологія (`created_at DESC`), presigned URL для фото (TTL `CAR_COMPLAINT_PRESIGNED_URL_EXPIRES_SECONDS`, дефолт `900` с), відображення списку додаткових звернень, редагування лише `admin_note` (через `AuditMixin`).
- ❌ **Не зберігати сирі фото скарг локально** і не створювати скаргу без прив'язки до валідної задачі розпізнавання.

## Tradeoffs & Alternatives

- **Перевіряти лише розмір номера (`plate_width_ratio`) — відхилено:** пропускає фото бампера/капота впритул (номер ~20% ширини, але авто займає 95% кадру й не видно місця паркування) та фото окремо знятого номера.
- **Просити друге «оглядове» фото всередині діалогу скарги — відхилено:** ускладнює FSM бота; натомість простіше й чистіше одразу пояснити мешканцю, який ракурс потрібен, щоб одне фото містило і читабельний номер, і місце розташування авто.
- **Виносити логіку `complaint_eligible` у `vms-ml-worker` — відхилено:** це бізнес-правило скарг, а не ML-інференс; тримаючи його на backend, пороги можна змінювати без перезбірки воркера на N100 і повторно застосовувати до вже збережених `result_payload`.

## Implementation Plan

### Фаза 1 — Підготовка (виконано)
1. Додати пороги `CAR_RECOGNITION_COMPLAINT_MAX_*` у `backend/src/config.py` та `.env.example`.
2. Реалізувати чистий хелпер `evaluate_complaint_photo_eligibility` у `backend/src/services/car_photo_recognition/complaint_eligibility.py`.
3. Покрити граничні кейси юніт-тестами в `backend/tests/test_car_photo_recognition.py`.

### Фаза 2 — Backend скарг та SQLAdmin
1. Додати моделі `CarComplaint` і `CarComplaintReport` (`backend/src/models/car_complaint.py`) + Alembic-міграцію + налаштування рейт-лімітів/cooldown у `backend/src/config.py` та `.env.example`.
2. Додати `build_car_complaint_s3_key`, `copy_object` та `generate_presigned_url` у `backend/src/services/s3.py`.
3. Розширити подію `car_photo_recognition_result` у `orchestrator.py`: для `found == False` і мешканців додавати `complaint_eligible` та `complaint_hint`.
4. Реалізувати сервіс `backend/src/services/car_complaints.py`, схеми `backend/src/schemas/car_complaint.py` та ендпоінти `POST /api/telegram/car-complaints/preview` і `POST /api/telegram/car-complaints`.
5. Додати `CarComplaintAdmin` (`backend/src/admin/car_complaint_admin.py`) і зареєструвати в `backend/src/main.py`.

### Фаза 3 — Telegram Bot
1. У `telegram-bot/src/handlers/notify.py`: показувати inline-кнопку «🚨 Повідомити охорону» (`CarComplaintStartCB`) при `found == False` і `complaint_eligible == True`; при `complaint_eligible == False` — дописувати `complaint_hint`.
2. Додати FSM-стан `CarComplaintState.waiting_for_confirmation`, клавіатури та обробник `telegram-bot/src/handlers/car_complaint.py` (preview → підтвердження «✅ Підтвердити» / «❌ Скасувати» → створення скарги + обробка cooldown/rate-limit/помилок).
3. Підключити роутер у `telegram-bot/src/main.py`.

## Verification

- [x] `evaluate_complaint_photo_eligibility` приймає як `CarPhotoRecognitionCallbackPayload`, так і raw `dict` (`result_payload`).
- [x] Unit-тести хелпера: нормальне фото з контекстом, номер на весь екран, макро без авто, номер поза боксом авто, авто впритул (>75% кадру), перекриття двох авто (вибір найменшого охоплюючого боксу), битий/failed payload.
- [x] Перевірка хелпера на реальних JSON-результатах `car1`–`car8` (7/7 фото з номером і контекстом проходять; `car3` без номера відхиляється з `missing_plate_bbox`).
- [x] Узгодження відкритих питань (SQLAdmin, `found == False`, підтвердження без коментаря, без статусів + `admin_note`, глобальний cooldown 48 год + `reports_count` + пер-юзер ліміти 5/год, 10/добу).
- [x] Тести Фази 2 (створення скарги, S3-копіювання в `claims/`, presigned URL, повторна валідація фото/бази/свіжості/власника, cooldown дедуплікація та `reports_count`, рейт-ліміти 5/год і 10/добу, 1 task = max 1 скарга, `orchestrator` передає `complaint_eligible`/`complaint_hint`, SQLAdmin view).
- [x] Тести Фази 3 (рендер кнопки/підказки в боті, пряме підтвердження, скасування, обробка `already_reported` і `429`, stale callback).

## Implementation Notes

- **2026-12-06:** Реалізовано Фазу 1: додано налаштування порогів у `backend/src/config.py` і `.env.example`, створено `backend/src/services/car_photo_recognition/complaint_eligibility.py` (експортовано через `__init__.py`) та додано 7 unit-тестів у `backend/tests/test_car_photo_recognition.py`. Усі 7 тестів і перевірка на реальних `car1`–`car8` пройшли успішно.
- **2026-12-07:** Реалізовано Фази 2 та 3:
  - Додано моделі `CarComplaint` і `CarComplaintReport` (`backend/src/models/car_complaint.py`) та міграцію `a7d8e9f0b1c2_add_car_complaints.py` (перевірено `upgrade head` → `downgrade -1` → `upgrade head` на PostgreSQL 15).
  - Розширено `backend/src/services/s3.py` (`build_car_complaint_s3_key`, `copy_object`, `generate_presigned_url`).
  - Реалізовано сервіс `backend/src/services/car_complaints.py`, схеми `backend/src/schemas/car_complaint.py`, ендпоінти `POST /api/telegram/car-complaints/preview` та `POST /api/telegram/car-complaints`, а також передачу `complaint_eligible`/`complaint_hint` з `orchestrator.py`.
  - Додано розділ `CarComplaintAdmin` у SQLAdmin (`backend/src/admin/car_complaint_admin.py`) у зворотній хронології з presigned URL прев'ю фото, списком додаткових звернень і редагуванням `admin_note`.
  - Реалізовано клієнтський FSM-флоу в Telegram-боті (`telegram-bot/src/handlers/car_complaint.py`, оновлено `notify.py`, `states.py`, `keyboards.py`, `main.py`).
  - Прогнано повні тестові набори у Docker: backend — 58/58 passed (включно з 14 новими тестами в `backend/tests/test_car_complaints.py`), telegram-bot — 29/29 passed (включно з 7 новими тестами в `telegram-bot/tests/test_car_complaints.py`). Під час тестування виявлено й виправлено звернення до expired атрибутів `task.*` після `db.rollback()` при помилці S3.
- **2026-12-07 (уточнення):** За рішенням користувача прибрано крок коментаря мешканця — бот після «Повідомити охорону» одразу переходить до підтвердження («✅ Підтвердити» / «❌ Скасувати»); видалено невикористовуване поле `comment` з моделей, міграції, схем, сервісу та SQLAdmin.
- **2026-12-07 (сповіщення отримувачам):** Додано поле `SystemSettings.complaint_recipient_ids` (JSON) та картку вибору отримувачів (адміни + охорона з індикацією підключеного Telegram) у `/admin/settings`. При створенні нової скарги backend публікує `new_car_complaint` у `vms_stream` (з presigned URL фото та даними мешканця), бот доставляє фото+підпис кожному обраному отримувачу з фолбеком на текст при помилці завантаження фото.
- **2026-12-10 (оновлення cooldown і лімітів):** Збільшено `CAR_COMPLAINT_PLATE_COOLDOWN_MINUTES` з `240` (4 год) до `2880` (48 год) з огляду на ночівлі/багатоденні візити гостей; пер-юзер ліміти оновлено до `5/год` і `10/добу`; у боті формат часу існуючої скарги оновлено на `о HH:MM` (сьогодні) або `DD.MM о HH:MM` (попередні дні).
- **2026-12-10 (тон повідомлень):** Переведено сповіщення охороні/адмінам, API-відповіді та SQLAdmin («Незареєстровані авто») на нейтральний інформаційний тон зі збереженням іконки 🚨 та згадки «скарга на авто» на екрані підтвердження й у підказці щодо ракурсу фото.
