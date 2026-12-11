# Журнал: feat/garmin-auth

## Раунд 1 code review (11.12.2026) — виправлення

Порядок для кожної знахідки: спершу тест, що відтворює проблему, і його падіння на старому коді; потім виправлення; потім тест зелений. Факти про бібліотеку перевірені у встановленому коді `garminconnect` 0.3.22 (`.venv/lib/python3.12/site-packages/garminconnect/`): `api/base.py` (`Garmin.login`, `_switch_account`), `client/tokens.py` (`token_file_path`, `dump`, `load`), `client/session.py` (`_persist_tokens`, `_refresh_session`), `client/transport.py` (HTTP 401 → `GarminConnectAuthenticationError`).

| Знахідка | Тест | Статус |
| --- | --- | --- |
| F1: `login_cli` викликав `garmin.login(str(directory))`, а бібліотека спершу завантажує наявні токени — пароль ігнорувався, CLI друкував успіх | `test_login_cli.py::test_ignores_existing_tokens_and_logs_in_with_credentials` | падав до: `assert [(('/private/…/tokens',), {})] == [((), {})]`; проходить після |
| F2: перевірка лише наявності файлу — старий файл приховував невдалий `dump()`, який `login()` глушить | `test_login_cli.py::test_failed_dump_exits_even_with_stale_token_file`, `test_saves_tokens_with_client_dump` | падали до: `DID NOT RAISE SystemExit` (надруковано «Logged in…» при старому файлі) і `assert [] == ['/…/tokens']` (dump не викликався); проходять після |
| F3a: кешований клієнт не перевалідовувався — прострочений токен давав сирий `GarminConnectAuthenticationError` з API-виклику | `test_auth.py::test_call_maps_auth_error_and_drops_cached_client`, `test_call_by_name_passes_arguments_and_returns_result`, `test_call_with_callable_receives_client`, `test_call_propagates_rate_limit_and_connection_errors_and_keeps_client[×2]` | падали до: `AttributeError: module 'garmin_mcp.auth' has no attribute 'call'`; проходять після |
| F3b: після нового логіну власника сервер тримав старий клієнт (і міг перезаписати новий файл старими токенами при refresh) | `test_auth.py::test_get_client_logs_in_again_when_token_file_changes`, `test_get_client_raises_when_token_file_removed_after_login` | падали до: `assert <FakeGarmin …> is not <FakeGarmin …>` (той самий клієнт) і `DID NOT RAISE GarminAuthRequired`; проходять після |
| F4: `token_dir()` робив `expanduser` до бібліотеки, тож її захист від `~otheruser` не спрацьовував; докстрінг `saved_token_file` був хибний | `test_auth.py::test_token_dir_refuses_other_users_home[~root/tokens, ~root, ~garmin-mcp-no-such-user/tokens]`, `test_get_client_refuses_other_users_home_without_login`, `test_login_cli.py::test_other_user_home_in_garmintokens_exits_before_prompting` | падали до: `DID NOT RAISE GarminAuthRequired` (`~root` → `/var/root/tokens`), а для невідомого користувача — `RuntimeError: Could not determine home directory.` (необроблений збій); повідомлення `get_client` було «No saved Garmin tokens in /var/root/tokens»; проходять після |

## Що змінено

- `auth.py`:
  - `call(fn, *args, **kwargs)` — єдина точка входу для інструментів: `fn` — назва методу `Garmin` або callable, що отримує клієнт першим аргументом. `GarminConnectAuthenticationError` → `GarminAuthRequired` (з `__cause__`), кешований клієнт скидається. Rate-limit і помилки з'єднання проходять без змін, клієнт лишається.
  - `get_client()` запам'ятовує `(st_ino, st_mtime_ns)` файлу токенів одразу після логіну (після — бо бібліотека може оновити файл під час логіну). Якщо файл змінився чи зник — клієнт скидається і логін іде з файлу заново. `threading.Lock` збережено.
  - `token_dir()` відкидає `~otheruser` до `expanduser` (те саме правило, що регулярка бібліотеки `^~[^/\\]`) і кидає `GarminAuthRequired`. Докстрінг `saved_token_file` виправлено (лише symlink).
- `login_cli.py`: спершу `token_dir()` (на `~otheruser` — вихід 1 з фіксованим повідомленням ще до запиту пароля), потім `os.environ.pop("GARMINTOKENS")`, `garmin.login()` без tokenstore (у бібліотеці це гарантує логін за email/паролем + MFA і жодного читання файлу), далі явний `garmin.client.dump(str(directory))`; `OSError`/`ValueError` → вихід 1 з фіксованим повідомленням без тексту винятку.
- Тести: `FakeGarmin` тепер, як бібліотека, бере `GARMINTOKENS` при `login()` без аргументу, має `client.dump` (`FakeTokenClient`) і метод `get_stats` для перевірки `call()`. Старий тест `test_missing_token_file_after_login_exits` прибрано (його поведінку замінює F2); у `test_prompts_for_password_with_getpass_and_never_prints_it` очікування оновлено під новий виклик `login()`.
- `CLAUDE.md`: «Architecture» — інструменти ходять у Garmin лише через `auth.call`; «Library notes» — уточнено поведінку `login(tokenstore)`, `dump`, `_persist_tokens` і `~otheruser`.

## Відомі обмеження

- Коли сервер сам оновлює токени (refresh пише файл), відбиток файлу змінюється, і наступний `get_client()` один раз перелогінюється з файлу (зайвий запит профілю). Свідомо прийнято: це рідко і безпечніше, ніж ризик тримати застарілий клієнт.
- Клієнт, скинутий під час виклику, що вже триває, ще може записати свої токени при refresh у цьому виклику — вузьке вікно, повністю не закривається без змін у бібліотеці.
- Реальний логін у Garmin не перевірявся (заборонено в задачі): поведінка `login()` без tokenstore підтверджена читанням коду бібліотеки, не запуском.

## Перевірка

- `uv run pytest -q` → 31 passed
- `uv run ruff check .` → All checks passed!
- `uv run ruff format --check .` → 15 files already formatted

## Раунд 2 code review (11.12.2026) — виправлення

Той самий порядок: тест → падіння на старому коді → виправлення → тест зелений.

| Знахідка | Тест | Статус |
| --- | --- | --- |
| R2-1 (important): `get_client()` брав відбиток файлу токенів (inode + mtime) **після** `garmin.login()`. Якщо власник запускав `garmin-mcp-login` під час логіну сервера, відбиток належав новому файлу, а клієнт тримав старі токени: застарілий клієнт лишався в кеші і при refresh міг перезаписати новий файл | `test_auth.py::test_get_client_logs_in_again_when_token_file_replaced_during_login` (фейковий `login()` підміняє файл посеред логіну) | падав до: `assert <FakeGarmin …> is not <FakeGarmin …>` (той самий клієнт); проходить після |
| R2-2 (nit, безпека): `GARMINTOKENS` може містити inline JSON токенів (бібліотека це приймає, `_looks_like_json`: після `strip()` починається з `{` або `[`). `token_dir()` вважав це шляхом: `GarminAuthRequired` друкував JSON з токенами, а CLI доходив до запиту email і створив би в cwd каталог з назвою-JSON (міг потрапити в публічний репозиторій) | `test_auth.py::test_token_dir_refuses_inline_token_json_without_echoing_it[object, leading-space, array]`, `test_get_client_refuses_inline_token_json_without_login`, `test_login_cli.py::test_inline_token_json_in_garmintokens_exits_before_prompting` | падали до: `DID NOT RAISE GarminAuthRequired` (×3), `assert 'secret' not in 'No saved Garmin tokens in {"di_token": "secret-inline-token", …}'`, `Failed: must exit before prompting`; проходять після |

### Що змінено

- `auth.py`:
  - `get_client()` бере відбиток файлу **до** `garmin.login()` і зберігає саме його. Якщо файл підмінили під час логіну, наступний виклик бачить інший відбиток і логіниться заново. Коли під час логіну файл переписує сама бібліотека (проактивний refresh), це коштує один зайвий логін пізніше. Те саме обмеження, що й у раунді 1.
  - `token_dir()` відкидає значення, схоже на JSON (та сама перевірка, що в приватному `_looks_like_json` бібліотеки; не імпортуємо, бо він приватний), з фіксованим повідомленням «GARMINTOKENS must be a directory path, not inline token data.» без самого значення.
  - `GarminAuthRequired` зберігає `reason` (короткий текст без підказки про `garmin-mcp-login`).
- `login_cli.py`: на `GarminAuthRequired` з `token_dir()` виходить з `Login failed: {error.reason}` ще до запиту email/пароля. `reason` — завжди одне з фіксованих повідомлень `token_dir()`, тож значення змінної не друкується. Повідомлення для `~otheruser` не змінилось.
- `tests/conftest.py`: фейковий `login(tokenstore)` більше не перезаписує **наявний** файл токенів, пише лише коли файлу ще нема. Так поводиться бібліотека: `login(tokenstore)` тільки завантажує токени (`client.load`), а пише файл лише при проактивному refresh. Без цього після виправлення R2-1 падали 5 старих тестів кешування (`test_logs_in_from_tokens_once_and_caches_client`, `test_call_by_name_passes_arguments_and_returns_result`, `test_call_propagates_rate_limit_and_connection_errors_and_keeps_client[×2]`, `test_get_client_logs_in_again_when_token_file_changes`), бо фейк міняв mtime файлу при кожному логіні.

### Перевірка

- `uv run pytest -q` → 37 passed
- `uv run ruff check .` → All checks passed!
- `uv run ruff format --check .` → 15 files already formatted
