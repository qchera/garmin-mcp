# Журнал: feat/health-tools

## Що зроблено (11.12.2026)

Шість нових інструментів, усі зареєстровані через `server._register` (read-only анотація + `_tool_errors`), до Garmin ходять лише через `auth.call`, вихід — тільки поля з allow-list у `shaping.py`.

| Інструмент | Виклики Garmin | Межа діапазону | Без `end_date` |
| --- | --- | --- | --- |
| `get_daily_summary` | `get_user_summary` на кожен день | 31 день | один день (`start_date`) |
| `get_sleep` | `get_sleep_data` на кожну ніч | 31 день | одна ніч |
| `get_hrv` | `get_hrv_data` на кожну ніч | 31 день | одна ніч |
| `get_body_composition` | один `get_body_composition` | 366 днів | сьогодні |
| `download_activity_fit` | `download_activity(id, ORIGINAL)` | — | — |
| `exercise_history` | один `get_activities_by_date` | 366 днів | сьогодні |

Рішення, ухвалені в межах задачі (не власником — варто підтвердити):

- **Дні без даних** у трьох щоденних інструментах дають запис з `date` і `null` у решті полів, а не пропуск: так прогалини видно, і `count` дорівнює кількості днів. Ніч, на яку Garmin повертає порожній `dailySleepDTO` (без `sleepTimeSeconds`), теж вся `null`, включно з `avgOvernightHrv` і `restingHeartRate` верхнього рівня. `date` у записі — завжди запитана дата.
- **`end_date` за замовчуванням** для щоденних інструментів — `start_date` (один день), щоб старий `start_date` не впирався в ліміт 31 день; для `get_body_composition` і `exercise_history` — сьогодні (як у `list_activities`).
- Від'ємний рівень стресу Garmin (-1/-2 — замало даних) → `null`.
- `muscleMass`/`boneMass`/`weight` = 0 → `null` (ваги не виміряли), а не 0 кг.
- `download_activity_fit`: назви членів zip ніколи не стають шляхами — пишеться лише `<GARMIN_FIT_DIR>/<activity_id>.fit` через тимчасовий файл у тій самій теці + `os.replace`; існуючий файл перезаписується; береться лише член з розширенням `.fit` (без урахування регістру); 0 або >1 таких членів, не-zip або файл >64 МіБ → `InvalidArgument`. Теку створюємо лише після успішної відповіді Garmin. 404 → `GarminNotFound("activity id N")`.
- `exercise_history`: збіг за `subCategory` або `category` після нормалізації (нижній регістр, пробіли/дефіси/підкреслення → `_`). Категорія (`BENCH_PRESS`) повертає кожен варіант окремим рядком. Якщо `subCategory` немає — ключ вправи = `category`. Числа — з `summarizedExerciseSets` Garmin, тобто без відокремлення розминки. Без збігу → `InvalidArgument` з до 20 ключами вправ за період (відсортовані).

Спільний розбір дат винесено в `tools/__init__.py` (`parse_date`, `date_range`, `each_day`); `list_activities` використовує `date_range` (тексти помилок ті самі, старі тести зелені).

## Тести (TDD)

Спершу написано тести (`tests/test_health.py`, `tests/test_fit_and_history.py`, розширено `tests/test_server.py`): 87 падали до реалізації. Синтетичні фікстури: `user_summary.json`, `sleep_data.json`, `hrv_data.json`, `body_composition.json` (вигадані значення, фейкові id `9876543x`); zip для `.fit` будується в тестах.

Покрито: перерахунок одиниць (секунди → хвилини, грами → кг, local epoch ms → час), відсутність персональних полів (`userProfileId/PK/Pk`, `owner*`, `uuid`, `samplePk`) у наскрізних викликах через `server.mcp.call_tool` для кожного інструмента, межі діапазонів (31/32, 366/367 днів) як `InvalidArgument` і як `ToolError`, `None`/порожні дні, zip зі шкідливими іменами (`../../escaped.fit`, абсолютний шлях, `a/../../x.fit`) — поза теку нічого не пишеться, тека з `GARMIN_FIT_DIR` (`tmp_path`, `~`), типова тека під `HOME`, варіанти назв вправ і повідомлення без збігу, реєстрація всіх 8 інструментів read-only, мапінг `GarminAuthRequired` для кожного (таблиця `VALID_ARGUMENTS`).

## Не перевірено

- Справжніх викликів Garmin у цій задачі не було: форми відповідей узято з перевірки власника 11.12.2026 (див. `CLAUDE.md`). Назви `lowStressDuration`/`mediumStressDuration`/`highStressDuration`/`activityStressDuration`/`uncategorizedStressDuration` і `bodyBatteryAtWakeTime` у типізованій моделі бібліотеки відсутні — варто звірити на живій відповіді.

## Раунд/виправлення (11.12.2026)

Рішення власника — D6 у `docs/DECISIONS.md`.

- **Порожні та збійні дні** (`tools/health.py`, `_one_day`): «No data received from server», 404, `None`/`{}` або відповідь без жодного значення (зокрема ніч з порожнім `dailySleepDTO`) → запис з `null` і `"error": "no_data"`; інші `GarminConnectConnectionError` → `"error": "unavailable"` (сирий текст помилки лише в лог). `GarminRateLimited`/`GarminAuthRequired` обривають виклик. Описи трьох інструментів пояснюють маркери. Тести: діапазон з порожнім (`None`, `{}`, виняток) і збійним днем для кожного інструмента — 4 записи, маркери на місці, `count` = 4; ліміт/вхід посеред діапазону — виняток, виклики зупиняються на тому дні; наскрізно через `call_tool`.
- **`download_activity_fit`**: `_register` отримав параметр `annotations` (типово `READ_ONLY`); інструмент має `WRITES_LOCAL_FILE` (`read_only_hint=False`, `destructive_hint=False`, `idempotent_hint=True`, `open_world_hint=True`), опис — «Writes <activity_id>.fit to GARMIN_FIT_DIR … changes nothing in Garmin». Тести сервера: усі інші інструменти read-only, у цього — саме ці анотації; мапінг `GarminAuthRequired` для кожного без змін.
- До виправлення падало 14 нових тестів (тести ліміту/входу посеред діапазону вже проходили — вони фіксують поведінку).

## /simplify (11.12.2026)

Застосовано: мапінг помилок Garmin перенесено в `auth.call` (`GarminNoData` ⊂ `GarminNotFound` для «No data received from server», `GarminUnavailable` для решти помилок з'єднання, зокрема під час входу; `server` його не мапить); `tools/` більше не імпортує класи помилок garminconnect; health-шейпери повертають `None` для дня без даних замість `_is_empty`, один `{**null_entry, "error": ...}`; `_per_day(method, key, shape, start, end)` — тіла інструментів в один рядок; дні після сьогодні → `no_data` без виклику Garmin; `tools.today()` і `MAX_YEAR_RANGE_DAYS` = 366 в `tools/__init__.py`; `exercise_history` будує рядок через `shaping.exercise_row`, спрощено текст без збігу (той самий); `activity_summary` через `_minutes`; у `_single_fit` прибрано перевірку `file_size` із заголовка (лишилась перевірка обмеженого читання); тести: спільні `personal_values`/`assert_no_personal_data`/`call_tool`/`serve` у `conftest`, прибрано дубль тесту ліміту 31 день. Вихід інструментів той самий (звірено зі старим кодом на днях з даними, `None`, `{}`, no-data, 5xx, 404).
Пропущено: серверний фільтр типу в `exercise_history` (потрібна жива перевірка, що `fitness_equipment` охоплює `strength_training`; повернутися з гілкою кешу); `sortorder="asc"` (потрібна перевірка документації бібліотеки); хелпер для перевикидання `GarminNotFound` (було до цієї гілки); потокове читання FIT (мала користь).

## Раунд 1 (/code-review high, 11.12.2026)

Три знахідки, усі в мапінгу помилок `auth.call`. Кожну спершу відтворено тестом через справжній `auth.call` і `FakeGarmin` (тести `test_r1_*`); тексти помилок бібліотеки звірено з кодом garminconnect 0.3.22 у `.venv`, а не вгадано.

| Знахідка | Тест | Статус |
| --- | --- | --- |
| R1-1. Помилка з'єднання під час входу ставала `GarminUnavailable`, тож `_one_day` ловив її на кожен день: діапазон 31 день = 31 спроба входу (суперечить D6). Те саме з запасним шляхом списку типів у `list_activities` (другий вхід). | `tests/test_health.py::test_r1_login_connection_error_aborts_range_with_one_login`, `tests/test_activities.py::test_r1_login_failure_is_not_a_type_list_fallback`, оновлено `tests/test_auth.py::test_call_maps_connection_errors_during_login_to_login_failed` | Виправлено: новий `auth.GarminLoginFailed` (не підклас `GarminUnavailable`), у `server._tool_errors` → фіксований текст «Could not reach Garmin to log in, try again in a few minutes» без сирого тексту Garmin; 404 під час входу не стає `GarminNotFound`. До виправлення падали обидва нові тести (31 вхід / 2 входи). |
| R1-2. День з `privacyProtected: true` бібліотека подає як `GarminConnectAuthenticationError("Authentication error")` (`api/health.py:143-144`); `auth.call` скидав клієнт і обривав діапазон «Garmin login needed». | `tests/test_health.py::test_r1_privacy_protected_day_is_no_data_and_keeps_client`; запобіжник `test_r1_rejected_token_mid_range_still_needs_login` (справжній 401 — «Authentication failed: ...», `api/_common.py:670-672`) | Виправлено: точний збіг з `_PRIVACY_PROTECTED_MESSAGE` → `GarminNoData` (день `no_data`), клієнт лишається. Запобіжник проходив і до виправлення — він фіксує поведінку. |
| R1-3. `_require_display_name()` (`api/base.py:864-868`) загортає будь-яку помилку завантаження профілю в `GarminConnectConnectionError("Could not load the Garmin social profile, ... Please log in again.")`; це ставало `unavailable` на кожен день із запитом профілю на кожен день. | `tests/test_health.py::test_r1_profile_failure_aborts_range_once_with_login_needed`, `test_r1_profile_failure_from_rate_limit_is_a_rate_limit` | Виправлено: точний збіг з `_PROFILE_FAILED_MESSAGE` → `GarminAuthRequired` (клієнт скинуто, один виклик, ToolError з `garmin-mcp-login`). Якщо причина (`__cause__`) — 429, це `GarminRateLimited`, а не «увійдіть знову»: бібліотека загортає і ліміт. |

Не зроблено: друге повідомлення `_require_display_name()` — «Display name is not set. ...» (`api/base.py:870-873`, профіль без імені) — лишається `unavailable` на кожен день; повторний вхід його не виправить, тож мапінг не очевидний — варто вирішити окремо.

До виправлення: 4 з 5 нових тестів у `test_health.py` падали (запобіжник R1-2 проходив), тест `test_activities.py` падав на відтворенні старої поведінки; після — усі проходять.

## Раунд 2 (/code-review medium, 11.12.2026)

Зміна підходу: помилку профілю більше не класифікуємо за `__cause__`. Чому: це другий раунд виправлень того самого мапінгу, а бібліотека загортає в одне повідомлення будь-яку причину (401, 429/427, 5xx, мережа), тож кожне нове розгалуження за причиною пропускало інший випадок. Тепер `_PROFILE_FAILED_MESSAGE` (будь-яка причина) → `auth.GarminProfileUnavailable`, «Display name is not set» (`_NO_DISPLAY_NAME_MESSAGE`, `api/base.py:870-873`) → `auth.GarminNoDisplayName` (підклас); обидва не `GarminUnavailable`, тож виклик обривається один раз, клієнт лишається. Справді недійсні токени дадуть 401 на наступному виклику API → `GarminAuthRequired`.

| Знахідка | Тест | Статус |
| --- | --- | --- |
| R2-a. Мережева помилка або 5xx під час перезавантаження профілю казала власнику запустити `garmin-mcp-login` і скидала робочий клієнт. | `tests/test_health.py::test_r2_profile_failure_aborts_once_and_keeps_client[r2a-503]` | Виправлено: ToolError «Garmin could not load your profile, try again in a few minutes; if it keeps failing, run `uv run garmin-mcp-login`», один запит, клієнт той самий. |
| R2-b. 427 або 429 глибше в ланцюжку причин теж ставали «login needed». | `test_r2_profile_failure_aborts_once_and_keeps_client[r2b-427]`, `[r2b-nested-429]` | Виправлено тим самим: причина більше не аналізується. |
| Не зроблене в R1: «Display name is not set» позначало кожен день `unavailable`. | `test_r2_display_name_not_set_aborts_once_and_keeps_client` | Виправлено: ToolError «Garmin account has no display name; set one in Garmin Connect», один запит, клієнт лишається. |

Тести R1-3 замінено: `test_r1_profile_failure_aborts_range_once_with_login_needed` переписано як `test_r2_profile_failure_aborts_once_and_keeps_client[no-cause]` (новий текст, клієнт не скидається), `test_r1_profile_failure_from_rate_limit_is_a_rate_limit` видалено (його очікування `GarminRateLimited` тепер навмисно хибне; випадок 429/427 покрито `r2b-*`). До виправлення падали всі 5 нових тестів (поведінково: «login needed», «rate limit» або 31 день `unavailable`); після — проходять.

## Перевірка

- `uv run pytest -q` → 201 passed (до задачі: 117 passed); після раунду виправлень — 221 passed; після /simplify — 221 passed
- `uv run ruff check .` → All checks passed!
- `uv run ruff format --check .` → 22 files already formatted
- Після раунду 1 (/code-review high): `uv run pytest -q` → 227 passed; `uv run ruff check .` → All checks passed!; `uv run ruff format --check .` → 22 files already formatted
- Після раунду 2 (/code-review medium): `uv run pytest -q` → 230 passed; `uv run ruff check .` → All checks passed!; `uv run ruff format --check .` → 22 files already formatted
