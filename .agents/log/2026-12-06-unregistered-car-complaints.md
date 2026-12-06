---
title: Скарги охороні на незареєстровані авто за фото
date: 2026-12-06
status: wip
related_paths:
  - backend/src/config.py
  - backend/src/services/car_photo_recognition/complaint_eligibility.py
  - backend/src/services/car_photo_recognition/orchestrator.py
  - backend/src/models/car_photo_recognition.py
  - backend/src/services/s3.py
  - telegram-bot/src/handlers/notify.py
  - telegram-bot/src/handlers/car_search.py
  - frontend/src/views/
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

### Відкриті питання (узгодити перед реалізацією основної фічі)

1. **Для яких результатів пошуку дозволяти скаргу?**
   - Лише коли авто взагалі відсутнє в базі (`found == False`), чи також коли знайдено лише прострочену/відхилену заявку?
2. **Чи потрібен додатковий крок від мешканця перед відправкою скарги?**
   - Миттєве створення за одним натисканням кнопки (з підтвердженням «Так/Скасувати»), чи опціональний коментар/локація (наприклад, «біля 3-го під'їзду, перекрило виїзд»)?
3. **Статуси скарги та дії охорони (потребує оновлення глосарію в `AGENTS.md` §5):**
   - Які статуси матиме скарга (наприклад, `NEW` → `IN_PROGRESS` / `RESOLVED` / `DISMISSED` чи простіше `NEW` → `RESOLVED` / `REJECTED`), і чи отримує мешканець сповіщення про реакцію охорони?
4. **Захист від дублів і спаму:**
   - Чи блокувати повторну скаргу на той самий номер (або `phash`) протягом N хвилин/годин (наприклад, 30–60 хв) і чи обмежувати кількість скарг від одного мешканця на добу?
5. **Де охорона переглядає скарги?**
   - Тільки на веб-дашборді охорони (WebSocket + окрема вкладка/секція з фото), чи додатково push-сповіщення в Telegram охороні?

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

### 2. Планований потік даних (Backend ↔ Bot ↔ Guard Dashboard)

```mermaid
sequenceDiagram
    participant R as Мешканець (Bot)
    participant B as Backend (FastAPI)
    participant S3 as OCI S3
    participant G as Охорона (Dashboard)

    R->>B: POST /api/telegram/car-photo-recognition
    Note over B: ML Worker → callback → БД пошук (found=False)
    B->>B: evaluate_complaint_photo_eligibility(payload)
    alt is_eligible == True
        B-->>R: vms_stream (complaint_eligible=True, task_id)
        Note over R: Картка «Авто не знайдено» + кнопка «🚨 Повідомити охорону»
        R->>B: POST /api/telegram/car-complaints {task_id, comment?}
        B->>B: Повторна перевірка task (власник, found=False, evaluate_complaint_photo_eligibility, anti-spam)
        B->>S3: CopyObject car-recognition/... → claims/YYYY/MM/<id>.jpg
        B->>G: WebSocket + сповіщення про нову скаргу
    else is_eligible == False
        B-->>R: vms_stream (complaint_eligible=False, complaint_hint=hint_text)
        Note over R: Картка «Авто не знайдено» + підказка про інший ракурс (без кнопки)
    end
```

### 3. Ключові інваріанти безпеки й консистентності

- ✅ **Подвійна перевірка (UI + Server):** `orchestrator.py` передає `complaint_eligible` + `complaint_hint` у `vms_stream` лише для рендеру кнопки/підказки, але ендпоінт створення скарги **обов'язково повторно** викликає `evaluate_complaint_photo_eligibility(task.result_payload)` та перевіряє, що `task.user_id == current_user.id` і термін актуальності `task.created_at` не сплив (наприклад, ≤ 15 хв).
- ✅ **Ізольоване зберігання фото скарг в S3:** при створенні скарги фото копіюється в `claims/YYYY/MM/<complaint_id>.jpg` (згідно з domain-first структурою S3 від 2026-12-05), щоб Lifecycle-правило автовидалення `car-recognition/` не знищило докази.
- ❌ **Не зберігати сирі фото скарг локально** і не створювати скаргу без прив'язки до `car_photo_recognition_tasks.id` (`recognition_task_id` FK).

## Tradeoffs & Alternatives

- **Перевіряти лише розмір номера (`plate_width_ratio`) — відхилено:** пропускає фото бампера/капота впритул (номер ~20% ширини, але авто займає 95% кадру й не видно місця паркування) та фото окремо знятого номера.
- **Просити друге «оглядове» фото всередині діалогу скарги — відхилено:** ускладнює FSM бота; натомість простіше й чистіше одразу пояснити мешканцю, який ракурс потрібен, щоб одне фото містило і читабельний номер, і місце розташування авто.
- **Виносити логіку `complaint_eligible` у `vms-ml-worker` — відхилено:** це бізнес-правило скарг, а не ML-інференс; тримаючи його на backend, пороги можна змінювати без перезбірки воркера на N100 і повторно застосовувати до вже збережених `result_payload`.

## Implementation Plan

### Фаза 1 — Підготовка (виконано)
1. Додати пороги `CAR_RECOGNITION_COMPLAINT_MAX_*` у `backend/src/config.py` та `.env.example`.
2. Реалізувати чистий хелпер `evaluate_complaint_photo_eligibility` у `backend/src/services/car_photo_recognition/complaint_eligibility.py`.
3. Покрити граничні кейси юніт-тестами в `backend/tests/test_car_photo_recognition.py`.

### Фаза 2 — Backend скарг (після узгодження відкритих питань)
1. Додати модель `CarComplaint` (з FK на `users.id` та `car_photo_recognition_tasks.id`, полями `plate_number`, `phash`, `s3_key`, `status`, `comment`, `resolved_by_id`, timestamps) + Alembic-міграцію та SQLAdmin view.
2. Додати `copy_object` та `build_car_complaint_s3_key` (`claims/YYYY/MM/<id>.jpg`) у `backend/src/services/s3.py` (+ presigned URL для перегляду фото охороною).
3. Розширити подію `car_photo_recognition_result` у `orchestrator.py`: для `found == False` додавати `complaint_eligible` та `complaint_hint`.
4. Додати `POST /api/telegram/car-complaints` (з перевіркою `evaluate_complaint_photo_eligibility`, антидублікатом по номеру/`phash` та WebSocket-подією для дашборду охорони) і REST-ендпоінти обробки скарг для охорони.

### Фаза 3 — Telegram Bot і Guard Dashboard
1. У `telegram-bot` (`notify.py` / `car_search.py`): показувати inline-кнопку «🚨 Повідомити охорону» лише при `found == False` і `complaint_eligible == True` (з автовидаленням кнопки за таймером); при `complaint_eligible == False` — дописувати `complaint_hint`.
2. Додати обробник callback кнопки (підтвердження + виклик `POST /api/telegram/car-complaints`).
3. У `frontend` (Guard Dashboard): відображення активних скарг із фото (presigned URL), номером, часом і кнопками зміни статусу в реальному часі через WebSocket.

## Verification

- [x] `evaluate_complaint_photo_eligibility` приймає як `CarPhotoRecognitionCallbackPayload`, так і raw `dict` (`result_payload`).
- [x] Unit-тести хелпера: нормальне фото з контекстом, номер на весь екран, макро без авто, номер поза боксом авто, авто впритул (>75% кадру), перекриття двох авто (вибір найменшого охоплюючого боксу), битий/failed payload.
- [x] Перевірка хелпера на реальних JSON-результатах `car1`–`car8` (7/7 фото з номером і контекстом проходять; `car3` без номера відхиляється з `missing_plate_bbox`).
- [ ] Узгодження відкритих питань (статуси, прострочені заявки, коментар, антиспам-вікно) та оновлення глосарію `AGENTS.md` §5.
- [ ] Тести Фаз 2–3 (створення скарги, S3-копіювання в `claims/`, відхилення непридатного фото на API, рендер кнопки/підказки в боті, відображення на Guard Dashboard).

## Implementation Notes

- **2026-12-06:** Реалізовано Фазу 1: додано налаштування порогів у `backend/src/config.py` і `.env.example`, створено `backend/src/services/car_photo_recognition/complaint_eligibility.py` (експортовано через `__init__.py`) та додано 7 unit-тестів у `backend/tests/test_car_photo_recognition.py`. Усі 7 тестів і перевірка на реальних `car1`–`car8` пройшли успішно.
