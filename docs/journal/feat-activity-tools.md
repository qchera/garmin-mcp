# Журнал: feat/activity-tools

## Раунд 1 code review (11.12.2026) — виправлення

Порядок для кожної знахідки: спершу тест, що відтворює проблему, і його падіння на старому коді; потім виправлення; потім тест зелений. Факти про бібліотеку перевірені у встановленому коді `garminconnect` 0.3.22 (`.venv/lib/python3.12/site-packages/garminconnect/`): `exceptions.py` (`GarminConnectNotFoundError` — підклас `GarminConnectConnectionError`), `client/transport.py` (HTTP 404 → `GarminConnectNotFoundError`), `api/activities.py` (`get_activity_types()` → `/activity-service/activity/activityTypes`), `typed.py` (`ActivityType`: `typeId`, `typeKey`, `parentTypeId`, `isHidden`).

| Знахідка | Тест | Статус |
| --- | --- | --- |
| F1 (important): 404 від Garmin для неіснуючого чи чужого id активності доходив до моделі лише як «Error executing tool get_activity» | `test_server.py::test_garmin_not_found_becomes_readable_tool_error` (через справжній `auth.call` і `FakeGarmin`), `test_server.py::test_not_found_without_context_is_generic`, `test_auth.py::test_call_maps_not_found_and_keeps_client`, `test_activities.py::test_get_activity_not_found_names_the_id` | падали до: `UnexpectedToolError('Error executing tool get_activity')` (×2) і `AttributeError: module 'garmin_mcp.auth' has no attribute 'GarminNotFound'` (×2); проходять після |
| F2 (important): фільтр `typeKey ==` пропускав підтипи — `running` не давав treadmill_running/trail_running, `cycling` — road_biking/indoor_cycling, хоча опис інструмента наводить їх як приклади | `test_activities.py::test_list_activities_parent_type_includes_sub_types[running, cycling, trail_running, strength_training, fitness_equipment]`, `test_list_activities_unknown_type_is_invalid_argument`, `test_list_activities_unknown_type_becomes_tool_error`, `test_list_activities_fetches_types_once_and_only_when_filtering`, `test_server.py::test_descriptions_mention_units` (опис згадує «sub types») | падали до: `assert [1] == [1, 2, 3]`, `assert [6] == [4, 5, 6]`, `assert [] == [7]`, `DID NOT RAISE InvalidArgument`, `DID NOT RAISE ToolError`, `assert 0 == 1` (типи не запитувались), `'sub types' not in` опис; `trail_running` і `strength_training` (точний збіг) проходили й до — це регресійні випадки; проходять після |

## Що змінено

- `auth.py`: новий `GarminNotFound(item=None)`; `call()` перетворює `GarminConnectNotFoundError` на `GarminNotFound` (з `__cause__`), клієнт лишається. Інші помилки з'єднання проходять без змін (`test_call_propagates_connection_errors_and_keeps_client` зелений).
- `server.py`: `_tool_errors` мапить `GarminNotFound` на `ToolError("Garmin has no such item (<item>)")`; сирий текст Garmin (URL) не потрапляє в повідомлення. Опис `list_activities` каже, що батьківський тип включає підтипи.
- `tools/activities.py`: `get_activity` перевикидає `GarminNotFound("activity id <id>")`. `list_activities` при заданому `activity_type` один раз за процес бере `get_activity_types()` (кеш `_type_ids`, порожню відповідь не кешує), будує typeKey → typeId; активність підходить, якщо її `typeKey` дорівнює запиту або `parentTypeId` дорівнює typeId запиту. Невідомий тип → `InvalidArgument` до запиту активностей. Тип у Garmin, як і раніше, не передається.
- Тести: синтетична фікстура `tests/fixtures/activity_types.json`; autouse-фікстура `empty_type_cache` скидає кеш типів; `test_list_activities_passes_dates_without_type` тепер очікує `get_activity_types` перед `get_activities_by_date`.
- `CLAUDE.md`: мапінг 404 і розв'язання типів у «Architecture»/«Library notes».

## Відомі обмеження

- Бібліотека анотує `get_activity_types()` як `dict[str, Any]`, а код очікує список об'єктів `{typeId, typeKey, parentTypeId}`; перевірено на реальному акаунті 11.12.2026: список із 156 об'єктів з ключами `typeId`, `typeKey`, `parentTypeId` (та ін.). Живий прогін фільтра за 30 днів: `strength_training` — 9, `fitness_equipment` — 9, `running` — 3, без фільтра — 14.
- Підтипи враховуються на один рівень (`parentTypeId`), без онуків.

## Перевірка

- `uv run pytest -q` → 107 passed
- `uv run ruff check .` → All checks passed!
- `uv run ruff format --check .` → 19 files already formatted

## Раунд 2 code review (11.12.2026) — виправлення

Той самий порядок: тест → падіння на старому коді → виправлення → тест зелений.

| Знахідка | Тест | Статус |
| --- | --- | --- |
| R2-1: `auth.call` перетворював `GarminConnectNotFoundError` на `GarminNotFound` і під час логіну (`get_client`), тож 404 логіну виглядав як «немає такого елемента» | `test_auth.py::test_call_does_not_map_not_found_during_login` | падав до: `garmin_mcp.auth.GarminNotFound` замість `GarminConnectNotFoundError`; проходить після (мапінг 404 лишився тільки навколо виклику API) |
| R2-2: `get_activity` перевикидав `GarminNotFound("activity id X")` і для 404 від `get_activity_exercise_sets`, хоча активність існує | `test_activities.py::test_get_activity_sets_not_found_returns_summary_without_sets` | падав до: `GarminNotFound: activity id 1000000002`; проходить після — зведення з `sets: []`, `exercises: []`, `total_reps: None` і warning у лозі |
| R2-3 + R2-4: збій `get_activity_types` (404, помилка з'єднання, 404 під час логіну, порожня / `None` / не-список відповідь) валив `list_activities` з фільтром | `test_activities.py::test_list_activities_type_list_failure_falls_back_to_exact_key[not_found, connection, login_not_found, empty, none, dict]`, `test_list_activities_type_list_rate_limit_and_auth_propagate[GarminRateLimited, GarminAuthRequired]` | падали до: `GarminNotFound` (1), `GarminConnectConnectionError` (1), `GarminConnectNotFoundError` (1), `InvalidArgument: unknown activity_type 'running'` (3); після — точний збіг typeKey, warning, кеш не заповнюється, `InvalidArgument` лише коли карта типів завантажена. Тест rate-limit/auth — регресійний, проходив і до |

## Що змінено (раунд 2)

- `auth.py`: прибрано мапінг `GarminConnectNotFoundError` навколо `get_client()`; docstring `call()` уточнено.
- `tools/activities.py`: `logger`; `_activity_type_ids()` повертає `None` (без кешу, з warning) при `GarminNotFound`/`GarminConnectConnectionError` або порожній/не-списковій відповіді; `list_activities` тоді фільтрує лише за точним typeKey і не кидає `InvalidArgument`. `get_activity`: 404 перевикидається з id тільки для виклику зведення; 404 від підходів → порожні деталі силового + warning.
- `CLAUDE.md`: уточнено мапінг 404 (лише виклик API) і fallback фільтра типів.

## Перевірка (раунд 2)

- `uv run pytest -q` → 117 passed (до виправлень: 8 failed, 109 passed)
- `uv run ruff check .` → All checks passed!
- `uv run ruff format --check .` → 19 files already formatted
