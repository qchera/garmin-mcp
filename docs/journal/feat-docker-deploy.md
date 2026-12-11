# Журнал: feat/docker-deploy

Рішення власника — D9 у `docs/DECISIONS.md`; runbook — `docs/deploy/hetzner.md`.

## Очікуваний результат

- `docker compose config` валідний (з тимчасовими файлами змінних); у конфігурації немає `ports:`, проєкт не підключено до `realbaza-web`.
- Сервіс `garmin-mcp`, запущений сам: `/health` → 200 `{"status":"ok"}`, `POST /mcp` без токена → 401, Docker HEALTHCHECK → `healthy`, процес від `uid=10001`, файлова система лише для читання.
- На порту 8000 хоста ніхто не слухає.
- `env_file` читається користувачем `deploy` (CLI `docker compose`), секретів у репозиторії немає.
- Рестарт контейнера `tailscale` не лишає `garmin-mcp` без мережі.
- Mac і сервер не користуються копіями одного файла токенів Garmin одночасно.
- `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .` — зелені.

## Знахідка → тест → статус

| Знахідка | Тест | Статус |
| --- | --- | --- |

## Раунд 1 (/code-review high) (12.12.2026)

| Знахідка | Тест | Статус |
| --- | --- | --- |
| (важлива) Права файлів змінних: CLI `docker compose` читає `env_file` від користувача, що його запускає (`deploy` у групі `docker`), тож тека `root 700` і файли `root 600` ламали `up`, `ps`, `logs`, `down`. | Не Python — тестом не покривається. Перевірка: команди кроку 3 і очікування `ls` у runbook; локально `docker compose config` читає файли змінних від звичайного користувача. На сервері не перевірено (власник виконує сам). | Виправлено: `/etc/garmin-mcp` — `root:deploy 750`, файли — `root:deploy 640`; у runbook пояснено, що група `docker` = root, тож доступ не розширюється; оновлено команди кроку 3, перевірку `ls` (без `sudo`) і коментар у `compose.yaml`. |
| (важлива) `network_mode: service:tailscale` зв'язує простори імен: рестарт демона `tailscale` лишав `garmin-mcp` без мережі. | Підхід змінено: окрема мережа Compose `garmin-mcp` (bridge, не `internal` — потрібен вихід до Garmin), `garmin-mcp` слухає `0.0.0.0:8000` у своєму контейнері, без `ports:`; `serve.json` → `http://garmin-mcp:8000`. `remote.bind_address` приймає `0.0.0.0` — вже покрито `test_bind_address_from_env`. Новий `test_initialize_accepts_a_non_localhost_host_header[garmin-mcp.tail0000.ts.net / garmin-mcp:8000]` — `Host` з Funnel і з імені сервісу → 200. Docker локально: копія `compose.yaml` у scratchpad з тимчасовими файлами змінних, запущено лише `garmin-mcp`, запити з одноразового контейнера в тій самій мережі. | Новий тест пройшов одразу (DNS-rebinding-захист уже вимкнено, D8); перевірка мутацією: з `enable_dns_rebinding_protection=True` обидва параметри падають, після відновлення — проходять. Docker: `config` валідний, `ports:` — 0; `http://garmin-mcp:8000/health` → 200 `{"status":"ok"}`; `POST /mcp` без токена → 401, `WWW-Authenticate: Bearer`; HEALTHCHECK → `healthy`; `PortBindings` `{}`; порт 8000 на Mac — `lsof` порожньо, `nc` → refused; `down -v` — контейнерів, мереж і томів не лишилось. Контейнер `tailscale` не запускався: проксі Funnel за іменем сервісу на сервері **не перевірено**. Runbook: схема, пояснення безпеки мережі, перевірки кроку 7 (порт 8000 і окремий рестарт), діагностика (рестарт лише `tailscale`, рядок про 502 замість рядка про namespace), D9 п. 2. |
| (важлива) Спільний refresh-токен: бібліотека зберігає новий refresh-токен від Garmin (`session.py`, `_refresh_di_token`), тож копії одного файла на Mac і на сервері не можна використовувати одночасно. | Не Python-код проєкту — тестом не покривається (поведінка Garmin щодо старого refresh-токена не перевірена). Перевірка: порядок кроків runbook. | Виправлено: новий крок 5.1 — до копіювання видалити stdio-запис `garmin` з Claude Desktop, перезапустити Desktop, зупинити етап A; прямо сказано, що після копіювання файл на Mac не використовує ніщо, а перелогін = вхід на Mac, копія, і нічого на Mac. Крок 9 тепер лише посилається на 5.1; розділ «Токени Garmin протухли» — те саме правило. Речення в D9 п. 4. |

## Раунд 2 (/code-review medium) (12.12.2026)

| Знахідка | Тест | Статус |
| --- | --- | --- |
| (важлива) Funnel проксіював би сам на себе: у сервісу `tailscale` був `hostname: garmin-mcp`, Docker прописує власне ім'я контейнера в його `/etc/hosts` з його ж IP, тож `http://garmin-mcp:8000` із `serve.json` вело в контейнер `tailscale` → 502. | Не Python — тестом не покривається. Docker локально: копія `compose.yaml` у scratchpad з тимчасовими файлами змінних, обидва сервіси, `tailscale` без ключа (чекає входу); у `tailscale` — `getent hosts garmin-mcp` і `wget http://garmin-mcp:8000/health`, до і після виправлення. | До: `getent` → 172.22.0.2 (IP самого `tailscale`), `wget` → `Connection refused`. Виправлено: `hostname: ts-garmin-mcp` (ім'я в tailnet лишається `TS_HOSTNAME=garmin-mcp`), коментар у `compose.yaml`. Після: `getent` → 172.22.0.3 (контейнер `garmin-mcp`), `/health` → 200 `{"status":"ok"}`. `down -v`, образи `garmin-mcp:r2test` і `tailscale/tailscale:v1.106.4` видалено. Runbook: пояснення біля `serve.json`, рядок діагностики 502, «Що перевірено локально». Сам Funnel **не перевірено** (немає ключа). |
| (важлива, безпека) Неправдиве твердження, що сервер доступний лише з мережі Compose: хост і процеси з мережею хоста дістаються до `<IP bridge>:8000`. | Не Python — тестом не покривається. Локально: одноразовий контейнер в іншій мережі Docker → `http://172.22.0.3:8000/health` → timeout (ізоляція мереж). Доступ хоста на Mac не перевірити (bridge у віртуальній машині Docker Desktop) — нова перевірка кроку 7 на сервері. | Виправлено текст у `compose.yaml` (шапка і коментар біля `GARMIN_MCP_HOST`) і в runbook («Як це влаштовано»): інші мережі Docker (`realbaza-web`) ізольовані; хост дістається — очікувано, бо доступ до хоста й так дає файл токенів Garmin, а `/mcp` вимагає bearer-токен; на публічному IP нічого немає (без `ports:`). Крок 7: рядок «Хост → контейнер» (200, очікувано) і необов'язковий «Мережа сайту → контейнер» (timeout). На сервері не перевірено (власник виконує сам). |

## Перевірка власника перед запуском (12.12.2026)

| Знахідка | Тест | Статус |
| --- | --- | --- |
| На сервері `deploy` не в групі `docker` (`docker stats` → `permission denied … docker.sock`), і власник так і лишає: членство в групі дорівнює root. Runbook припускав членство (команди без `sudo`, файли змінних `root:deploy 750/640` «бо CLI читає їх від `deploy`»). | Не Python — тестом не покривається; перевірка: `grep` по runbook — жодної серверної команди `docker` без `sudo`. На сервері не перевірено (власник виконує сам). | Виправлено: усі команди `docker`/`docker compose` у runbook (кроки 0, 6, 7, 10, 11, діагностика, скорочення `…`) — через `sudo`; файли змінних знову `root:root 700/600` (compose під `sudo` читає їх від root), перевірка `ls`/`sed` кроку 3 — через `sudo`; коментар у `compose.yaml`. |

## Розгортання 12.12.2026

Власник розгорнув на сервері Hetzner за runbook `docs/deploy/hetzner.md`.

| Перевірка | Очікувано | Фактично |
| --- | --- | --- |
| `docker compose up -d --build` на сервері | збирається; «кілька хвилин» за runbook | 17 с |
| `… ps` | `garmin-mcp` `(healthy)` | `healthy` |
| Сертифікат Funnel | видано після входу вузла | видано за ~37 с |
| `/health` через вхід Funnel | 200 `{"status":"ok"}` | 200 (з Mac у tailnet — лише через `--resolve` на IP з `dig @1.1.1.1`; звичайний `curl` дав `000`, див. крок 7) |
| `POST /mcp` без токена | 401 | 401 |
| `tools/list` з токеном | 7 інструментів | 7 |
| Конектор у claude.ai | «No sign-in» + заголовок `authorization` за runbook | UI відмовив («To send Authorization, choose 'API key' as the sign-in method»); працює sign-in method **API key**, лише токен, Send as `Authorization: Bearer` — runbook виправлено |
| Реальні дані в Claude | сон за вчора | дані сну прийшли: Garmin прийняв запити з IP Hetzner з `GARMIN_API_IMPERSONATE=1`; чи працює без impersonate — **не перевірялось** |
| Логи | без tracebacks і токенів | за секунди після видачі сертифіката — сканери (`/.env`, `/.git/HEAD`, `wp-admin`) → 401, IP контейнера `tailscale` (172.x); очікувано, нотатку і фільтр `grep -vE '" 401$'` додано в runbook |

Ще відкрито:

- перевірка після ребуту сервера (крок 7, «Ребут»);
- перевірка сайту (`realbaza.com.ua` і таймер `realbaza-update`, крок 7);
- прибрати `TS_AUTHKEY` з `/etc/garmin-mcp/tailscale.env` (крок 6);
- нотатка в `realbaza/docs/HOSTING.md` (розділ «Нотатка для репозиторію realbaza»).
