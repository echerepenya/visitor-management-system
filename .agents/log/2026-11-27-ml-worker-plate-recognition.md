---
title: Інтеграція vms-ml-worker та розпізнавання номерів за фото (адміни)
date: 2026-11-27
status: done
related_paths:
  - backend/src/config.py
  - backend/src/models/car_photo_recognition.py
  - backend/src/schemas/car_photo_recognition.py
  - backend/src/services/s3.py
  - backend/src/services/car_photo_recognition/
  - backend/src/routers/car_photo_recognition.py
  - backend/src/routers/telegram.py
  - backend/src/scheduler.py
  - telegram-bot/src/handlers/car_photo_recognition.py
  - telegram-bot/src/handlers/notify.py
  - telegram-bot/src/services/stream_listener.py
---

# Інтеграція vms-ml-worker та розпізнавання номерів за фото (адміни)

## Background

У системі існує розділений зв'язок між `backend` і `telegram-bot` ([Принцип зв'язку Backend та Telegram Bot](./2026-04-01-backend-bot-communication.md)). Додається інтеграція із зовнішнім сервісом `vms-ml-worker` (працює на Intel N100 з OpenVINO over WireGuard `10.77.77.1`: `vehicle-detection-0202`, `yolo-v9-t-640-license-plates-end2end`, `cct_s_v2_global` OCR, OpenCV quality + `pHash`), який читає задачі з Redis Stream (`ml:tasks`), завантажує фото з S3/OCI та надсилає результат через HTTP callback (`POST /api/internal/ml-callback`).

## Problem

На поточному етапі потрібно дати адміністраторам можливість надіслати фото авто на головному екрані Telegram-бота, автоматично розпізнати номер через `vms-ml-worker`, перевірити авто по базі ЖК та показати результат із `confidence` та часом обробки. Функціонал скарг і доступ для звичайних мешканців поки поза скоупом, але структура має дозволяти легко додати їх у наступній ітерації (включно з `phash`).

## Questions & Answers

1. **Де зберігати контекст задачі розпізнавання?**
   - Відповідь: Таблиця `car_photo_recognition_tasks` у PostgreSQL + Alembic-міграція (`phash`, історія та FK для скарг одразу готові, атомарна ідемпотентність через `UPDATE ... WHERE status = 'pending'`).
2. **Які записи в БД вважати перепусткою при перевірці розпізнаного номера?**
   - Відповідь: Орієнтуватись на існуючий пошук машин по номеру для мешканців (`cars` + усі заявки `guest_requests`, плюс активні `guest_parking_requests`), розрізняючи активні перепустки (`NEW` / активна гостьова парковка) та завершені/прострочені заявки.
3. **Хто завантажує фото в S3 і публікує задачу в `ml:tasks`?**
   - Відповідь: Через Backend (`Bot -> POST /api/telegram/car-photo-recognition -> Backend -> S3 + Redis ml:tasks`) — S3-креденшали лише в backend, адмін-права перевіряються в PostgreSQL, без race condition по `status_message_id`.
4. **Доменний неймінг (`ml` vs `car_photo_recognition`)**
   - Уточнення користувача: уникати надто загальних назв на кшталт `ml` / `ml-checks` у доменному коді та S3-префіксах — використовувати змістовне `car_photo_recognition` / `car-photo-recognition`, зберігаючи зворотну сумісність дефолтів протоколу з `vms-ml-worker` (`ml:tasks`, `/api/internal/ml-callback`).
5. **Чи обмежувати фото крупного номера для пошуку, чи тільки для майбутніх скарг охороні?**
   - Відповідь: Обмеження лише для можливості створити скаргу (пошук по номеру крупним планом залишається дозволеним). Якщо фото занадто близьке / не видно оточення авто — не показувати кнопку створення скарги, а виводити підказку перефотографувати авто з іншого ракурсу, щоб було видно саме авто і місце паркування.

## Decision

- **Потік даних:**
  1. `telegram-bot` (`handlers/car_photo_recognition.py`, підключений **до** `car_search.router`): ловить `StateFilter(None), F.photo` лише для адмінів (`is_admin` або `is_superadmin`). Для мешканців поведінка головного екрана не змінюється. Альбоми (`media_group_id`) дедуплікуються через Redis `SET NX EX 30` (`car_photo_media_group:...`, обробляється перше фото без крашу і спаму).
  2. Бот надсилає `⏳ Аналізую фото...`, завантажує найбільший варіант фото (`photo[-1]`) і робить `POST /api/telegram/car-photo-recognition` (multipart) з `telegram_id`, `chat_id`, `status_message_id` та байтами фото.
  3. `backend` перевіряє `user.is_admin or user.is_superadmin` в БД, генерує `task_id` (UUIDv4), завантажує фото в S3 (`car-recognition/YYYY/MM/<task_id>.jpg`), створює запис `CarPhotoRecognitionTask(status='pending')` в PostgreSQL та додає задачу в Redis Stream `CAR_RECOGNITION_REDIS_STREAM` (дефолт `car_photo_recognition:tasks`).
  4. `vms-ml-worker` викликає `POST /api/internal/car-photo-recognition-callback` (конфігурується через `CAR_RECOGNITION_CALLBACK_PATH`) з `X-Internal-Token` (constant-time перевірка `hmac.compare_digest`).
  5. `backend` атомарно переводить `CarPhotoRecognitionTask` із `pending` у `completed`/`failed` (повторний callback із тим самим `task_id` повертає `200 OK` без дублювання повідомлень), зберігає `phash` і метадані, обирає найкращий номер (пріоритет `is_valid_ua_plate == true`, далі max `confidence`).
     - Якщо номер впевнено розпізнано (`confidence >= CAR_RECOGNITION_MIN_CONFIDENCE`) — шукає авто в БД у тому самому форматі, що й `/api/telegram/car-search` (з обрізанням ПДн `owner`/`phone`/`apartment` для звичайних мешканців на бекенді) та шле `outcome="recognized"` із `car_search_result` і `requester` у `vms_stream`.
     - Якщо номер не розпізнано впевнено, немає авто, воркер повернув помилку або стався таймаут — формує повідомлення через `formatter.py` із пропозицією ввести номер вручну звичайним способом і шле `outcome="fallback"` у `vms_stream`.
  6. `telegram-bot` (`stream_listener.py` → `notify.py`) редагує повідомлення `status_message_id`: для `outcome="recognized"` перевикористовує `render_car_card` (ідентична картка пошуку авто + різний рівень деталізації для адміна/охорони vs мешканця + inline-кнопка зв'язку з власником із автовидаленням через 120 с); для `outcome="fallback"` — показує підказку пошуку вручну (`parse_mode=None`).
  7. `scheduler.py` перевіряє прострочені `pending` задачі (`CAR_RECOGNITION_TASK_TIMEOUT_SECONDS`), переводить у `timed_out` та надсилає повідомлення про недоступність воркера + пошук вручну у `vms_stream`.

- **Нормалізація і пошук номера (`services/car_photo_recognition/plate_matcher.py`):**
  - ✅ Використовувати `normalize_plate` і шукати в `cars`, активних `guest_requests` (`NEW`), активних `guest_parking_requests` та історії `guest_requests` (відповідає режиму `full` у пошуку авто для мешканців).
  - ✅ Обрізати ПДн (`owner`, `phone`, `apartment`) для звичайних мешканців уже на рівні backend перед публікацією у `vms_stream` (плюс перевірка в `render_car_card`).
- **Перевірка придатності фото для майбутньої скарги охороні (на базі `result_payload`, без змін контракту воркера):**
  - ✅ Пошук авто по фото працює незалежно від ракурсу/розміру номера; обмеження діє виключно на дозвіл створити скаргу при негативному результаті пошуку.
  - ✅ Backend оцінює придатність фото за вже наявними координатами з `result_payload` (`quality.width/height`, `detections[]`, `plates[].bbox`):
    1. у `detections` є реальне авто (`car`/`truck`/`bus`/`motorcycle`), а не лише `has_vehicle=True` через номер;
    2. бокс розпізнаного номера належить боксу цього авто;
    3. збережено контекст сцени: `plate_width_ratio <= 0.35`, `plate_area_ratio <= 0.04`, `vehicle_area_ratio <= 0.75` (пороги виносяться в налаштування backend).
  - ✅ Якщо фото не проходить перевірку — кнопка скарги не показується (і backend відхиляє створення скарги за цим `task_id`), натомість бот виводить підказку зробити фото здалеку / з іншого ракурсу, щоб було видно авто та місце його розташування.
  - ❌ Не вимагати окремого другого кроку завантаження оглядового фото в діалозі скарги.

## Tradeoffs & Alternatives

- **Redis-only зберігання задач (відхилено):** простіше без міграції, але вже в наступній ітерації зі скаргами та `phash` все одно знадобиться таблиця в PostgreSQL.
- **Пряме завантаження в S3 з бота (відхилено):** потребує дублювання S3-креденшалів і SDK у двох сервісах та створює ризик race condition, якщо callback прийде до збереження `status_message_id`.

## Verification

- [x] Unit/integration тести backend: авторизація та ідемпотентність callback, вибір номера + поріг + `confidence`, пошук по БД (кирилиця/латиниця: авто мешканця, активна перепустка, гостьова парковка, завершена/прострочена заявка, не знайдено), сценарії низького confidence / без авто / розмито-темно / failed / timeout, перевірка адмін-прав при створенні задачі.
- [x] Unit тести telegram-bot: доступ тільки адмінам на головному екрані (`StateFilter(None)`), ігнор мешканців та активних FSM-станів, обробка `media_group_id`, редагування статус-повідомлення при `car_photo_recognition_result` (+ фолбек на `send_message`).
- [x] Перевірка Alembic-міграції (`upgrade head` → `downgrade -1` → `upgrade head`) на чистому PostgreSQL 15.
- [x] Ручна перевірка з реальним `vms-ml-worker` та OCI S3 у dev-середовищі.

## Implementation Notes

- **2026-11-27:** Початково реалізовано з префіксами `ml*`; після рев'ю перейменовано всі доменні модулі, таблицю (`car_photo_recognition_tasks`), S3-префікс (`car-photo-recognition/YYYY/MM/<task_id>.jpg`), ендпоінт бота (`/api/telegram/car-photo-recognition`), подію `vms_stream` (`car_photo_recognition_result`), змінні оточення (`CAR_RECOGNITION_*`, `S3_USE_PATH_STYLE`), а також синхронно з `vms-ml-worker` перейменовано дефолти стріму (`car_photo_recognition:tasks` / `:dlq`) та callback (`/api/internal/car-photo-recognition-callback`).
- **2026-11-30:** `backend` у продакшн `docker-compose.yml` залишається без відкритого порту `10.77.77.1:8000` (доступний через `proxy_net`); `vms-ml-worker` надсилає callback на зовнішній HTTPS URL API через Proxy Manager (`CALLBACK_URL`, авторизація заголовком `X-Internal-Token`).
- **2026-12-05:** Затверджено domain-first структуру загального S3-бакета (`vms-prod` / `vms-dev`) без проміжного `photos/`: `car-recognition/YYYY/MM/<task_id>.jpg` (під короткий Lifecycle TTL), а майбутні розділи (`claims/`, `exports/`, `backups/`) — на верхньому рівні.
- **2026-12-06:** Виправлено баг у `backend/src/services/s3.py`: `botocore.config.Config.__init__` має сигнатуру `(*args, **kwargs)`, через що `request_checksum_calculation="when_required"` не передавався і OCI повертав `SignatureDoesNotMatch` на `PutObject` у `boto3==1.38.27`. Перевірку переведено на `Config.OPTION_DEFAULTS`, додано unit-тест, `HEAD`/`PUT` на OCI підтверджено (`200`/`200`).
- **2026-12-06 (відповіді бота):** Уніфіковано відповідь при розпізнаному номері з існуючим пошуком авто (`render_car_card` у боті + `lookup_car_search_card` на бекенді з фільтрацією ПДн для мешканців vs адмінів/охорони та кнопкою зв'язку з власником). При низькій впевненості, відсутності авто, помилці чи недоступності воркера бот пропонує ввести номер вручну звичайним способом.
- **2026-12-06 (виключення охорони):** Режим контролю в'їзду (`entry`, `role == "guard"`) не змінюється і не використовує фото — `IsAdminFilter` у боті та `POST /api/telegram/car-photo-recognition` на бекенді явно відхиляють користувачів із роллю `guard` (навіть якщо у них стоїть `is_admin`/`is_superadmin`).
- **2026-12-06 (відкрито всім мешканцям + rate limit):** Фічу відкрито для всіх авторизованих мешканців (`role == "resident"` — `IsResidentFilter` у боті та `user.role == UserRole.RESIDENT` на бекенді, охорона лишається виключеною). Додано Redis rate limit на бекенді: 5 фото на хвилину на користувача (`CAR_RECOGNITION_RATE_LIMIT_MAX_REQUESTS=5`, `CAR_RECOGNITION_RATE_LIMIT_WINDOW_SECONDS=60`, `HTTP 429` → підказка зачекати або ввести номер вручну).
- **2026-12-06 (детектор авто у `vms-ml-worker` + вимоги до фото для скарг):** У `vms-ml-worker` замінено однокласову `vehicle-detection-0202` (давала хибні спрацювання на будівлях/документах/суцільному фоні) на багатокласову COCO `yolov10s.onnx` (`VEHICLE_CONFIDENCE_THRESHOLD=0.50`, `VEHICLE_MIN_AREA_RATIO=0.01`), а `has_vehicle` прив'язано до реального авто або валідного UA-номера. Зафіксовано рішення щодо перевірки ракурсу фото для майбутніх скарг охороні на стороні backend.
- **2026-12-06 (фіналізація):** Ручне тестування з реальним `vms-ml-worker` та OCI S3 виконано, хелпер перевірки придатності фото (`complaint_eligibility.py`) підготовлено, запис переведено у статус `done`. Подальший розвиток функціоналу скарг винесено в [Скарги охороні на незареєстровані авто за фото](./2026-12-06-unregistered-car-complaints.md).
