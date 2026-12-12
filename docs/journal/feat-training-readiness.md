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
| `get_training_readiness` за 7 днів | 7 записів; Garmin викликано 1 раз; у записі `date, score, level, feedback, factors{sleep, recovery_time, hrv, acute_load, stress_history}`; порожній день — усі null + `"error": "no_data"` |
| діапазон > 31 дня | `InvalidArgument` |
| `get_training_status(date)` | статус, гостре/хронічне навантаження, VO2max; без персональних id |
| `get_daily_brief(date)` | `sleep`, `hrv`, `training_readiness` за `date`, `yesterday` (підсумок `date-1`), `body_battery_at_wake`; повторний виклик — 0 запитів до Garmin (кеш) |
| частина брифу недоступна | інші частини повертаються; відсутня — з `error` (`no_data`/`unavailable`), як D6 |
| HTTP / stdio | 10 / 11 інструментів |

## Відкриті питання

- Чи є в `get_training_status` великі масиви історії, які варто не віддавати — вирішити після живої перевірки.
