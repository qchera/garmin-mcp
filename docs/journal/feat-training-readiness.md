# feat/training-readiness — готовність до тренування, статус тренувань, денний бриф

Рішення власника — [D10](../DECISIONS.md). Гілка створена 12.12.2026 від `main` (`51dbf32`); роботу продовжує нова сесія.

## Стартова точка для нової сесії

1. **Жива перевірка форм відповідей** (3–4 запити до Garmin). Токени на Mac **більше не використовуються** — вони перенесені на сервер (D9 п. 4); не логінитись на Mac заново без рішення власника. Запропонувати власнику один раз виконати на сервері в контейнері (`sudo docker compose -f deploy/docker/compose.yaml exec garmin-mcp python -c ...`) скрипт, що друкує **лише ключі й типи** (не значення) відповідей `get_training_readiness_range(d-3, d)`, `get_training_readiness(d)`, `get_training_status(d)`.
2. Синтетичні фікстури (`tests/fixtures/`) за перевіреними ключами — без реальних значень.
3. Шейпери в `shaping.py` (allow-list, без персональних id), інструменти в `tools/health.py` (readiness — через `_per_day(..., whole_range=...)`, як `_hrv_range`), бриф — у `tools/` поруч; реєстрація в `server.TOOLS` (не `local_only`) → stdio 11, HTTP 10.
4. Тести спершу, потім код; `uv run pytest`, `ruff check`, `ruff format --check`.
5. `/simplify` → коміт `refactor:` → `/code-review high` → журнал «знахідка → тест → статус» → `medium`.
6. Оновити README (список інструментів), CLAUDE.md (кількість інструментів, перевірені форми), handoff для проєкту Health у `~/Downloads`.
7. Злиття в main і пуш — лише з дозволу власника; потім на сервері `cd /opt/garmin-mcp && git pull && sudo docker compose -f deploy/docker/compose.yaml up -d --build`.

## Очікуваний результат (узгодити перед кодом)

| Перевірка | Очікувано |
|---|---|
| `get_training_readiness` за 7 днів | 7 записів; Garmin викликано 1 раз; у записі `date, computed_at (timestampLocal), score, level, feedback_short, feedback_long, sleep_score, recovery_time_min, recovery_time_change, acute_load, hrv_weekly_avg, valid_sleep, factors{sleep_score, sleep_history, recovery_time, hrv, acute_load, stress_history}` (кожен — `{percent, feedback}`); порожній день — усі null + `"error": "no_data"`; без `deviceId`/`userProfilePK` |
| діапазон > 31 дня | `InvalidArgument` |
| `get_training_status(date)` | `status_code`, `status` (фраза Garmin), `since`, `paused`, `fitness_trend`, `load{acute, chronic, chronic_min, chronic_max, acwr, acwr_percent, acwr_status}`, `load_balance{aerobic_low, aerobic_high, anaerobic` — кожен `{load, target_min, target_max}`, `feedback}`, `vo2max{value, precise, date}`; запис основного пристрою (`primaryTrainingDevice`, інакше перший); без id пристрою (ключ мапи теж), `userId`, `recordedDevices`, акліматизації (висота) |
| `get_daily_brief(date)` | `sleep`, `hrv`, `training_readiness` за `date`, `yesterday` (підсумок `date-1`), `body_battery_at_wake`; повторний виклик — 0 запитів до Garmin (кеш) |
| частина брифу недоступна | інші частини повертаються; відсутня — з `error` (`no_data`/`unavailable`), як D6 |
| HTTP / stdio | 10 / 11 інструментів |

## Жива перевірка форм — 12.12.2026 (сервер, контейнер, лише ключі й типи)

- `get_training_readiness_range(d-3, d)` → `list[4]`, **рівно один запис на день**; `get_training_readiness(d)` → `list[1]` з тими самими ключами. `inputContext` у всіх записах `None` — правило D10 п. 2 (`AFTER_WAKEUP_RESET`, інакше найновіший за `timestampLocal`) лишаємо, на цьому акаунті спрацьовує гілка «найновіший».
- Ключі запису readiness: `acuteLoad, acwrFactorFeedback, acwrFactorPercent, calendarDate, deviceId, feedbackLong, feedbackShort, hrvFactorFeedback, hrvFactorPercent, hrvWeeklyAverage, inputContext, level, primaryActivityTracker, recoveryTime, recoveryTimeChangePhrase, recoveryTimeFactorFeedback, recoveryTimeFactorPercent, score, sleepHistoryFactorFeedback, sleepHistoryFactorPercent, sleepScore, sleepScoreFactorFeedback, sleepScoreFactorPercent, stressHistoryFactorFeedback, stressHistoryFactorPercent, timestamp, timestampLocal, userProfilePK, validSleep`. Персональні: `deviceId`, `userProfilePK`.
- `get_training_status(d)` → dict: `mostRecentTrainingStatus{latestTrainingStatusData{<deviceId>: {...}}, recordedDevices[], lastPrimarySyncDate, showSelector, userId}`, `mostRecentTrainingLoadBalance{metricsTrainingLoadBalanceDTOMap{<deviceId>: {...}}, recordedDevices[], userId}`, `mostRecentVO2Max{generic{vo2MaxValue, vo2MaxPreciseValue, calendarDate, sport, subSport, maxMetCategory, fitnessAge*}, cycling, heatAltitudeAcclimation{... currentAltitude ...}, userId}`, `heatAltitudeAcclimationDTO`, `userId`. Мапи **ключовані id пристрою** (персональне — ключ не віддавати). `recordedDevices[]` має `deviceName`, `imageURL`. Великих масивів історії **немає** (відкрите питання закрите).
- Ключі запису пристрою (перевірено тим самим запуском): `latestTrainingStatusData[dev]` — `acuteTrainingLoadDTO{acwrPercent, acwrStatus, acwrStatusFeedback, dailyAcuteChronicWorkloadRatio, dailyTrainingLoadAcute, dailyTrainingLoadChronic, maxTrainingLoadChronic, minTrainingLoadChronic}`, `calendarDate, deviceId, fitnessTrend, fitnessTrendSport, loadLevelTrend, loadTunnelMax, loadTunnelMin, primaryTrainingDevice, sinceDate, sport, subSport, timestamp, trainingPaused, trainingStatus, trainingStatusFeedbackPhrase, weeklyTrainingLoad`; `metricsTrainingLoadBalanceDTOMap[dev]` — `calendarDate, deviceId, monthlyLoadAerobicHigh/Low, monthlyLoadAnaerobic` з `*TargetMin/*TargetMax`, `primaryTrainingDevice, trainingBalanceFeedbackPhrase`; `mostRecentVO2Max.generic` — `calendarDate, fitnessAge, fitnessAgeDescription, maxMetCategory, sport, subSport, vo2MaxPreciseValue, vo2MaxValue`. `timestampLocal` має вигляд `2026-12-11T11:26:35.0`.
- `trainingStatus` — число-код; зміст несе `trainingStatusFeedbackPhrase` (рядок). Віддаємо обидва.

- `recoveryTime` — **хвилини** (перевірено 12.12.2026: за 11.12 запис із `timestampLocal` 11:26 мав 627 ≈ 10,5 год, Garmin Connect показував ~10 год; за 12.12 — 1, застосунок — 0 год). Поле віддаємо як `recovery_time_min`.
- Єдиний запис дня — не обов'язково ранковий: за 11.12 `timestampLocal` 11:26, тобто це останній перерахунок, а не замір після пробудження.

## Рішення власника в ході роботи

- 12.12.2026: поле `computed_at` (= `timestampLocal`) у записі готовності — день має один запис, і це останній перерахунок, а не ранковий замір.
- 12.12.2026: `get_training_status` за день без даних — за D6 (запис із null + `"error": "no_data"`/`"unavailable"`), а не `ToolError`, як щоденні метрики й бриф.

## Відкриті питання

Немає.

## Рецензія коду — раунд 1 (`/code-review high`, PR #1, 12.12.2026)

| # | Знахідка | Тест | Статус |
|---|---|---|---|
| 1 | `get_training_status` віддає лише `"date": day` і губить власні `calendarDate` запису статусу й запису балансу навантаження: якщо годинник не синхронізувався, Garmin повертає найсвіжіший старіший запис (`mostRecent*`), і він виглядає як виміряний на запитану дату | запис основного пристрою з `calendarDate` старшою за запитаний день → у виході `status_date` і `load_balance.date` дорівнюють власним датам записів (`test_training_status_keeps_the_dates_garmin_computed_each_part`, до виправлення — `KeyError: 'status_date'`) | виправлено, 408 passed |

## Рецензія коду — раунд 2 (`/code-review medium`, PR #1, 12.12.2026)

| # | Знахідка | Тест | Статус |
|---|---|---|---|
| 2 | `get_daily_brief()` без дати бере `dates.today()` = дата сервера; у Docker `TZ` не задано → UTC, і о 01:30 за Києвом бриф показує позавчорашню ніч (те саме зсуває «сьогодні» для кешу й майбутніх днів) | у `deploy/docker/compose.yaml` сервіс `garmin-mcp` має `TZ: Europe/Kyiv` (у базовому образі `python:3.12.16-slim-trixie` є `/usr/share/zoneinfo/Europe/Kyiv`, перевірено 12.12.2026); опис брифу каже, що типова дата — дата сервера (`tests/test_deploy.py::test_garmin_mcp_service_runs_in_the_owners_time_zone`, до виправлення — `AssertionError`, TZ відсутній) | виправлено, 409 passed; діє на сервері після `up -d --build` |

## Рецензія коду — раунд 3 (`/code-review medium`, PR #1, 12.12.2026)

Знахідок немає. Пайплайн рецензій завершено.
