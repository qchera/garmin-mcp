# Журнал: feat/remote-http

Рішення власника — D8 у `docs/DECISIONS.md`.

## Очікуваний результат

Перевіряється тестами без мережі (`uv run pytest -q`, `tests/test_http.py`: справжній ASGI-застосунок через starlette `TestClient`, `auth.call` підмінено) і одним локальним smoke-тестом без викликів Garmin:

- `/mcp` без заголовка, з неправильним токеном, з префіксом токена, з порожнім, зі схемою `Basic`, без схеми, з зайвим хвостом → 401, тіло `{"error": "unauthorized"}`, `WWW-Authenticate: Bearer`, токена у відповіді немає; невідомий шлях без токена → 401, не 404.
- З правильним токеном: `initialize` → 200; `tools/list` → рівно 7 інструментів без `download_activity_fit`; `tools/call get_hrv` → дані з фейка, один виклик `get_hrv_data_range`.
- `GET /health` без токена → 200 `{"status":"ok"}`.
- Запуск без `GARMIN_MCP_TOKEN`, з порожнім або 31-символьним → вихід з кодом ≠ 0, повідомлення в stderr називає змінну й «32», але не значення; неправильний `GARMIN_MCP_PORT` → так само.
- stdio-сервер (`server.mcp`) — 8 інструментів; `garmin-mcp` без прапорця — stdio, з `--http` — HTTP.
- Хук імітації: `GARMIN_API_IMPERSONATE` = `1`/`true` → `_api_session` замінено на сесію `curl_cffi` (`impersonate="chrome"`, `discard_cookies=True`), ще до `login()`; вимкнено → сесію не чіпає; атрибута немає → лог-помилка і `RuntimeError`.
- Токен і заголовок `Authorization` не з'являються в жодному записі логів під час 401 і 200.
- Smoke: `/health` → 200, `/mcp` без токена → 401, `initialize` з токеном → 200; stdout порожній, токена в логах немає.

## Знахідка → тест → статус

| Знахідка | Тест | Статус |
| --- | --- | --- |

## Результат (11.12.2026)

- До реалізації `tests/test_http.py` не збирався (немає `garmin_mcp.remote`); після — 40 нових тестів, усього 317 passed. Перевірка мутаціями: дозволити будь-яку схему авторизації → падає `basic-scheme`; реєструвати `download_activity_fit` і через HTTP → падають 2 тести (7 інструментів, анотації). `ruff check` і `ruff format --check` — зелені.
- Smoke (випадковий вільний порт, одноразовий токен): `/health` → 200 `{"status":"ok"}`; `POST /mcp` без токена → 401 з `WWW-Authenticate: Bearer`; `initialize` з токеном → 200 JSON; stdout — 0 байт; токена в логах — 0 входжень.
- Не перевірено: справжній клієнт Claude (custom connector), Tailscale Funnel, імітація проти справжнього Garmin з IP дата-центру.

## /simplify (11.12.2026)

Прохід по `git diff main...feat/remote-http` з чотирьох боків: повторне використання, спрощення, ефективність, рівень виправлення.

Застосовано:

- `remote.BearerAuth`: відповідь 401 тепер — starlette `JSONResponse(..., status_code=401, headers={"WWW-Authenticate": "Bearer"})` замість ручних ASGI-повідомлень `http.response.start`/`body` з власним `content-length`; прибрано константу `_UNAUTHORIZED_BODY` та імпорт `json`. Статус, `Content-Type: application/json`, `WWW-Authenticate: Bearer` і JSON-тіло ті самі; лише тіло тепер компактне (`{"error":"unauthorized"}` без пробілу, як у всіх відповідей starlette).
- `tests/test_http.py`: повтор «initialize + заголовки з `MCP-Protocol-Version`» винесено в `initialized(client)`, а запит `tools/call get_hrv`, що повторювався у двох тестах, — у константу `GET_HRV`.

Пропущено:

- SDK-шний `mcp.server.auth` (`BearerAuthBackend`/`RequireAuthMiddleware`) замість власного `BearerAuth`: потребує `TokenVerifier` і `AuthSettings` (issuer URL, метадані RFC 9728) — інша поведінка відповідей і більше налаштувань для статичного токена.
- `server.mcp` будується під час імпорту й у режимі `--http`, де не використовується (зайві 8 реєстрацій інструментів при старті): копійки часу, а лінива побудова змінила б імпортну поведінку, на яку спираються тести.
- `_serve` дублює `run_streamable_http_async` з SDK: свідомо, бо SDK не дає передати `log_config=None` (access-лог uvicorn пішов би в stdout).
- `apply_api_impersonation` читає змінну середовища при кожному логіні в `get_client()`: логін рідкісний, ціна нульова.

## Раунд 1 (/code-review high) (11.12.2026)

| Знахідка | Тест | Статус |
| --- | --- | --- |
| (важлива) З `GARMIN_API_IMPERSONATE=1` бібліотека не повторює запит після тайм-ауту чи обриву з'єднання: garminconnect 0.3.22 повторює лише `requests.ConnectionError`/`requests.Timeout` (`api/_common.py`, `_handle_api_errors`, `_has_network_cause`), а curl_cffi 0.17.1 кидає власні `curl_cffi.requests.exceptions.Timeout`/`ConnectionError`/`DNSError`, які не є їхніми підкласами; помилка одразу ставала `GarminConnectConnectionError` → `GarminUnavailable`. | `test_impersonated_session_keeps_the_library_retry[timeout/connection/dns]` — справжній `Garmin.connectapi` → `_run_request`, `curl_cffi.requests.Session.request` підмінено (перший виклик кидає помилку curl_cffi, другий — відповідь 200), `time.sleep` бекофу підмінено: очікується 2 запити, 1 пауза, успіх. `test_impersonated_session_translates_errors_with_the_cause_chained` (`__cause__` — оригінальна помилка), `test_impersonated_session_leaves_other_errors_alone` (`InvalidURL` не чіпається). | До виправлення 4 тести падали (`GarminConnectConnectionError: Connection error: ...` без повтору; `curl_cffi...Timeout` замість `requests.exceptions.Timeout`). Виправлено: `auth._ImpersonatedSession` (підклас `curl_cffi.requests.Session`) перекидає `ConnectTimeout`/`Timeout`/`ProxyError`/`SSLError`/`ConnectionError` curl_cffi як однойменні класи `requests.exceptions` з `from`; докстрінг `apply_api_impersonation` виправлено. Пройшли. |
| (дрібна, безпека) `BearerAuth` пропускав до застосунку будь-який не-http ASGI scope, зокрема `websocket` без токена. | `test_websocket_without_the_token_is_closed_with_1008[missing/wrong]`, `test_websocket_with_the_token_reaches_the_app`, `test_lifespan_passes_through_and_http_is_unchanged`, `test_unknown_scope_type_does_not_reach_the_app` — `BearerAuth` над записувальним ASGI-застосунком. | До виправлення 3 тести падали (websocket без токена доходив до застосунку; невідомий scope теж). Виправлено: проходить лише `lifespan`; `websocket` без правильного токена закривається `websocket.close` з кодом 1008, з токеном — проходить; інші типи scope відкидаються. Пройшли. |

Також README: заголовки запиту для custom connector — не бета; шлях Customize → Connectors → Add custom connector, Authentication «No sign-in», заголовок `authorization` = `Bearer <токен>`; на Free — один custom connector (за support.claude.com 11175166 і claude.com/docs/connectors/custom/remote-mcp, як передав власник; сторінки цим агентом не відкривались).

## Раунд 2 (/code-review medium) (11.12.2026)

Підхід змінено: замість списку з 5 класів curl_cffi сесія перекидає за базовим класом — будь-який `CurlError` стає `requests.exceptions.Timeout` (родина тайм-аутів) або `ConnectionError` (решта), бо список удруге виявився неповним, а `Session.request` перетворює кожну помилку libcurl на підклас `CurlError` (`code2error`).

| Знахідка | Тест | Статус |
| --- | --- | --- |
| (важлива) Список класів із раунду 1 неповний: curl_cffi 0.17.1 кидає `HTTPError` для CURLE_HTTP2 (16), HTTP2_STREAM (92), HTTP3 (95) і `IncompleteRead` для PARTIAL_FILE (18) — це обриви транспорту, але вони не мапились, тож бібліотека не повторювала запит і не загортала помилку як мережеву. | `test_impersonated_session_keeps_the_library_retry[http2/http2-stream/incomplete-read]` — справжній `connectapi` → `_run_request`, перший запит кидає помилку curl_cffi, другий — 200: очікується 2 запити, 1 пауза. `test_impersonated_session_turns_other_curl_errors_into_connection_errors` (`__cause__` — оригінал), `test_impersonated_session_leaves_non_curl_errors_alone` (`TypeError` без змін), `test_impersonated_session_leaves_other_errors_alone` (`InvalidURL` — curl-помилка й `ValueError` — без змін, щоб не повторювати). Статуси: `test_a_404_response_is_not_found_without_retry` (404 → `GarminNotFound` через `auth.call`, 1 запит), `test_a_5xx_response_keeps_the_library_retry_and_error` (500 → 4 запити, 3 паузи, `GarminUnavailable` «API Error 500»); у `..._cause_chained` перевірено `session.raise_for_status is False`. | До виправлення 3 параметри retry-тесту падали (`curl_cffi...HTTPError`/`IncompleteRead` без повтору); тести статусів проходили й до, і після (бібліотека не викликає `raise_for_status`, а читає `status_code` у `_run_request`; сесія створюється без `raise_for_status`, тож `request()` за статус не кидає). Виправлено: `auth._ImpersonatedSession.request` ловить `CurlError`; `ValueError`-підкласи пропускає; `Timeout` → `requests.exceptions.Timeout`, решта → `requests.exceptions.ConnectionError`, обидва з `from`; `_REQUESTS_ERRORS` прибрано. 334 passed, `ruff check`/`format --check` зелені. |
