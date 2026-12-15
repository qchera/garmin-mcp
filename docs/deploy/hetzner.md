# Етап B: сервер на VPS Hetzner (`realbaza`) у Docker Compose

Runbook для етапу B з рішення D9 ([`docs/DECISIONS.md`](../DECISIONS.md)): `garmin-mcp --http` працює в Docker на наявному VPS Hetzner CX23 (`realbaza`, Ubuntu 24.04, x86), поряд із продом сайту РеалБази, а назовні його виводить **окремий вузол Tailscale** `garmin-mcp` через Tailscale Funnel.

Перевірено за документацією станом на 12.12.2026; образ зібрано й перевірено локально (див. «Що перевірено»). Чого не вдалося перевірити — позначено **«не перевірено»**. Джерела — в кінці.

**Усі кроки на сервері, в адмінці Tailscale і в Claude виконує власник.** Агент нічого на сервері не запускає.

## Головні правила

1. **Ніколи не запускайте `garmin-mcp-login` на сервері** (D8 п. 3): з березня 2026 Garmin обмежує скриптові входи через SSO, часто для всього акаунта. Токени Garmin створюються лише на Mac і копіюються.
2. **Сайт не чіпаємо:** `/opt/realbaza/*`, `/etc/realbaza/*`, мережа `realbaza-web`, `cloudflared`, таймер `realbaza-update`, Cloudflare, вузол Tailscale `realbaza` і його тег `tag:realbaza`. У `compose.yaml` немає `ports:` і немає зовнішніх мереж — так і має лишатися (Docker обходить ufw, тому будь-який опублікований порт був би відкритий в інтернет).
3. **Секрети** (`GARMIN_MCP_TOKEN`, `GARMIN_WIDGET_TOKEN`, ключ Tailscale, файл токенів Garmin) — не в чат, не в git, не в аргументи команд, не на скриншоти.

## Як це влаштовано

```
claude.ai (сервери Anthropic) ──HTTPS──▶ Funnel ▶ вузол tailnet «garmin-mcp» (контейнер tailscale)
                                                      │ http://garmin-mcp:8000
                                                      │ мережа Compose «garmin-mcp» (bridge, без ports:)
                                                      ▼
                                       контейнер garmin-mcp, 0.0.0.0:8000 у власному контейнері
                                       (/mcp, /widget, /health) ──▶ інтернет: Garmin
```

Контейнери мають кожен свій мережевий простір імен і спілкуються через окрему мережу Compose (bridge) `garmin-mcp`, тож кожен можна перезапустити окремо: рестарт `tailscale` не відрізає `garmin-mcp` від мережі.

Чому `0.0.0.0` всередині контейнера і не `internal: true` — безпечно:

- `garmin-mcp` слухає всі інтерфейси **свого** контейнера, тобто його адресу в мережі `garmin-mcp`. Хто дістається до `<IP контейнера>:8000`:
  - **інші мережі Docker** (зокрема `realbaza-web` сайту) — ні: Docker ізолює bridge-мережі одну від одної. Проєкт не підключено до `realbaza-web`, а в мережі `garmin-mcp` лише два контейнери цього проєкту;
  - **сам хост** і процеси з мережею хоста — так, через bridge. Це очікувано: хто має доступ до хоста, і так може прочитати файл токенів Garmin, а `/mcp` однаково вимагає bearer-токен;
  - **публічний IP** — ні: у `compose.yaml` немає `ports:`, тож на хості нічого не опубліковано, і порт 8000 не слухає на `0.0.0.0` хоста;
- Docker обходить ufw лише для **опублікованих** портів (`ports:`), а тут не опубліковано нічого;
- мережа не `internal`, бо `garmin-mcp` ходить назовні до Garmin; вихідний доступ не відкриває вхідного;
- `/mcp` однаково закрито bearer-токеном, і DNS-rebinding-захист SDK вимкнено свідомо (D8): з Funnel заголовок `Host` — `garmin-mcp.<tailnet>.ts.net` (перевірено тестом `test_initialize_accepts_a_non_localhost_host_header`).

- [`deploy/docker/compose.yaml`](../../deploy/docker/compose.yaml) — проєкт Compose `garmin-mcp`, два сервіси:
  - `tailscale` — офіційний образ `tailscale/tailscale`, у режимі userspace networking (мережевий стек Tailscale працює як звичайна програма, без пристрою `/dev/net/tun` і без `NET_ADMIN`), стан — у named volume;
  - `garmin-mcp` — образ із [`Dockerfile`](../../Dockerfile): користувач 10001, файлова система лише для читання, без capabilities, `no-new-privileges`; писати може лише в теку з токенами Garmin і в теку звітів віджета; Docker HEALTHCHECK опитує `/health`.
  - логи обох контейнерів обмежено: 3 файли × 10 МБ (≈30 МБ на контейнер), бо типовий драйвер `json-file` розміру не обмежує, а сканери стукають у Funnel щодня.
- [`deploy/docker/serve.json`](../../deploy/docker/serve.json) — конфігурація Serve/Funnel: HTTPS на 443 → `http://garmin-mcp:8000` (ім'я сервісу Compose, його розв'язує DNS Docker), `AllowFunnel` увімкнено. Тому Docker-`hostname` контейнера `tailscale` — `ts-garmin-mcp`, а не `garmin-mcp`: Docker прописує власне ім'я контейнера в його `/etc/hosts` з його ж IP, і `garmin-mcp` вело б контейнер `tailscale` сам на себе (502). Ім'я вузла в tailnet задає `TS_HOSTNAME=garmin-mcp`. `${TS_CERT_DOMAIN}` контейнер підставляє сам (`garmin-mcp.<tailnet>.ts.net`).
- Funnel дозволено лише тегу `tag:garmin-mcp` ([`deploy/tailscale-policy-snippet.hujson`](../../deploy/tailscale-policy-snippet.hujson)). Вузол `realbaza` Funnel не отримує.

Адреса конектора: `https://garmin-mcp.<tailnet>.ts.net/mcp`.

## 0. Попередні перевірки на сервері

```bash
ssh deploy@realbaza
free -m                                   # вільної пам'яті має бути хоча б ~500 МБ
sudo docker stats --no-stream             # скільки займають контейнери сайту
sudo docker compose version               # потрібен Compose v2 (команда `docker compose`)
curl -sS -o /dev/null -w '%{http_code}\n' https://connectapi.garmin.com/   # будь-який HTTP-код = з'єднання є
```

Ліміти в `compose.yaml`: 256 МБ на кожен контейнер. Якщо пам'яті впритул — спершу скажіть, не запускайте.

## 1. Адмінка Tailscale: політика і ключ

### 1.1. DNS

Admin console → **DNS**: мають бути увімкнені **MagicDNS** і **HTTPS Certificates**. Якщо HTTPS ще не ввімкнено: імена машин і назва tailnet потрапляють у публічний журнал сертифікатів (Certificate Transparency), тому назва вузла `garmin-mcp` не має містити нічого особистого (не містить).

### 1.2. Політика tailnet

Admin console → **Access controls** → редактор політики. Відкрийте [`deploy/tailscale-policy-snippet.hujson`](../../deploy/tailscale-policy-snippet.hujson) і **допишіть** його записи в наявні розділи:

- у `tagOwners` — `"tag:garmin-mcp": ["autogroup:admin"]`;
- у `nodeAttrs` (створіть розділ, якщо його немає) — `{"target": ["tag:garmin-mcp"], "attr": ["funnel"]}`.

Правила для `tag:realbaza` не змінюйте; в `grants`/`acls` нічого додавати не треба (вузол із тегом без правил нікуди не має доступу, а Funnel потребує лише атрибута `funnel`). Збережіть. Після цього оновіть копію політики в репозиторії realbaza (`deploy/tailscale-policy.hujson`) — окремою гілкою і PR там.

### 1.3. Ключ авторизації (auth key)

Admin console → **Settings → Keys → Generate auth key**:

| Поле | Значення | Чому |
|---|---|---|
| Description | `garmin-mcp docker` | |
| Reusable | **вимкнено** | ключ потрібен один раз — для першого входу контейнера |
| Expiration | 1 день | після першого входу ключ більше не потрібен |
| Ephemeral | **вимкнено** | ефемерний вузол видаляється, щойно відключився, — після нічного ребуту адреса зникла б |
| Pre-approved | **увімкнено** | якщо в tailnet увімкнено підтвердження пристроїв (device approval), вузол не чекатиме ручного схвалення |
| Tags | `tag:garmin-mcp` | тег з'являється тут після кроку 1.2 |

Скопіюйте ключ (`tskey-auth-…`) — він знадобиться в кроці 3, і більше ніде. Для вузла з тегом термін дії ключа вузла (key expiry) типово вимкнено, тож періодично перелогінювати його не треба.

## 2. Код на сервері

```bash
sudo install -d -o deploy -g deploy -m 755 /opt/garmin-mcp
git clone https://github.com/qchera/garmin-mcp /opt/garmin-mcp
cd /opt/garmin-mcp && git log --oneline -1
```

## 3. Файли змінних (`root`, тека 700, файли 600)

`deploy` не в групі `docker` (членство в ній дорівнює root), тож усі команди `docker` і `docker compose` у цьому runbook — через `sudo`. `env_file` читає не демон Docker, а сам CLI `docker compose`, тобто від root: тека — `root:root 700`, файли — `root:root 600`, і їх не бачить ніхто, крім root (зокрема й `deploy` без `sudo`).

Значення вводите в `nano`, вони не потрапляють ні в shell history, ні в чат.

Створіть теку і ключ Tailscale (з Mac):

```bash
ssh -t deploy@realbaza 'sudo install -d -o root -g root -m 700 /etc/garmin-mcp && sudo install -m 600 -o root -g root /dev/null /etc/garmin-mcp/tailscale.env && sudo nano /etc/garmin-mcp/tailscale.env'
```

Вміст:

```ini
TS_AUTHKEY=<ключ з кроку 1.3>
```

Змінні сервера:

```bash
ssh -t deploy@realbaza 'sudo install -m 600 -o root -g root /dev/null /etc/garmin-mcp/env && sudo nano /etc/garmin-mcp/env'
```

Вміст (токен — з кроку 4):

```ini
GARMIN_MCP_TOKEN=<токен з менеджера паролів>
GARMIN_API_IMPERSONATE=1
```

`GARMINTOKENS`, `GARMIN_REPORT_DIR`, `GARMIN_MCP_HOST` і `GARMIN_MCP_PORT` задані в `compose.yaml` — у цей файл їх не пишіть. `GARMIN_API_IMPERSONATE=1` вмикаємо одразу: запити з IP дата-центру Garmin може відхиляти з 403 (D8 п. 4); як Garmin ставиться саме до IP Hetzner — **не перевірено**.

Перевірка (лише назви, без значень):

```bash
sudo ls -la /etc/garmin-mcp                     # drwx------ root root .; -rw------- root root env, tailscale.env
sudo sed 's/=.*/=…/' /etc/garmin-mcp/env /etc/garmin-mcp/tailscale.env
```

## 4. Токен доступу (на Mac)

```bash
cd ~/PycharmProjects/garmin-mcp && uv run garmin-mcp-token
```

Збережіть рядок у менеджер паролів (запис «garmin-mcp bearer token») і вставте його в `/etc/garmin-mcp/env` у кроці 3. Краще новий токен, а не той, що був на етапі A.

## 5. Токени Garmin з Mac на сервер

### 5.1. Спершу вимкнути все, що на Mac користується токенами

Під час оновлення токенів бібліотека зберігає новий refresh-токен, який повертає Garmin (ротація, `_refresh_di_token` у `garminconnect/client/session.py`); чи діє після цього старий — **не перевірено**, тож розраховуємо, що ні. Тому Mac і сервер **ніколи не користуються копіями одного файла токенів одночасно**: хто оновить першим, може зламати копію іншого. До копіювання:

1. Claude Desktop: видаліть запис `garmin` з `mcpServers` у `~/Library/Application Support/Claude/claude_desktop_config.json` (той, що запускає `uv run --directory /Users/qchera/PycharmProjects/garmin-mcp garmin-mcp`), збережіть і **перезапустіть Claude Desktop**. Локальний `claude mcp` із stdio-сервером `garmin`, якщо додавали, теж приберіть (`claude mcp remove garmin`).
2. Якщо на Mac працює етап A — зупиніть його (`mac-tailscale.md`, «Перехід на етап B»: Funnel off і `launchctl bootout`).

**Після копіювання файл `~/.garminconnect/garmin_tokens.json` на Mac не використовує ніщо.** Пізніший перелогін = увійти на Mac (`uv run garmin-mcp-login`), знову скопіювати (крок 5.2) і знову нічого на Mac з цими токенами не запускати.

### 5.2. Копіювання

На **Mac** — свіжий вхід (якщо токени давні) і копія у тимчасовий файл у домашній теці `deploy`:

```bash
uv run garmin-mcp-login                          # лише якщо токени протухли
scp ~/.garminconnect/garmin_tokens.json deploy@realbaza:garmin_tokens.json.tmp
```

На **сервері** — перенести в закриту теку з власником 10001 (користувач контейнера) і стерти тимчасову копію:

```bash
sudo install -d -o 10001 -g 10001 -m 700 /var/lib/garmin-mcp/garminconnect
sudo install -o 10001 -g 10001 -m 600 ~/garmin_tokens.json.tmp /var/lib/garmin-mcp/garminconnect/garmin_tokens.json
shred -u ~/garmin_tokens.json.tmp
sudo ls -la /var/lib/garmin-mcp/garminconnect    # drwx------ 10001 10001; -rw------- 10001 10001
```

Вміст файла на екран не виводьте. Теку `/var/lib/garmin-mcp/garminconnect` треба створити до запуску: `compose.yaml` не дає Docker створити її самому (вона була б від root, і сервер не зміг би оновлювати токени).

### 5.3. Тека звітів віджета

`compose.yaml` монтує її завжди, навіть якщо віджет не ввімкнено (тоді вона порожня), тож створіть її **до** `up`, з тим самим власником 10001:

```bash
sudo install -d -o 10001 -g 10001 -m 700 /var/lib/garmin-mcp/reports
sudo ls -la /var/lib/garmin-mcp                  # garminconnect і reports: drwx------ 10001 10001
```

## 6. Запуск

```bash
cd /opt/garmin-mcp
sudo docker compose -f deploy/docker/compose.yaml up -d --build
sudo docker compose -f deploy/docker/compose.yaml ps            # garmin-mcp: (healthy) за ~15–30 с
sudo docker compose -f deploy/docker/compose.yaml logs --tail=50
```

Збирання на сервері вперше — кілька хвилин (тягне `python:3.12-slim` і залежності; локально на Mac з кешем — 19 с). У логах `tailscale` має бути вхід і застосування serve-конфігурації; у логах `garmin-mcp` — `Uvicorn running on http://0.0.0.0:8000` (це адреса всередині контейнера, не хоста).

Після першого успішного запуску вузол уже має стан у volume, а одноразовий ключ використано. Можна прибрати його з файла: `sudo nano /etc/garmin-mcp/tailscale.env` → видалити рядок `TS_AUTHKEY` (`TS_AUTH_ONCE=true` у `compose.yaml` і так не логіниться повторно, поки стан є).

В адмінці Tailscale (Machines) має з'явитися `garmin-mcp` з тегом `tag:garmin-mcp`, без «Expires».

## 7. Перевірки

З Mac. Якщо Mac у tailnet, звичайний `curl https://garmin-mcp.<tailnet>.ts.net/...` дає `000`: MagicDNS веде Mac на tailnet-IP вузла, а політика свідомо не дає учасникам доступу до `tag:garmin-mcp`. Публічний DNS (`dig @1.1.1.1`) повертає IP вхідних вузлів Funnel — тож перевіряйте через них (`--resolve`) або з пристрою поза tailnet. Команди нижче — для zsh (`R` — масив):

```bash
URL=https://garmin-mcp.<tailnet>.ts.net
IP=$(dig +short garmin-mcp.<tailnet>.ts.net @1.1.1.1 | head -1); R=(--resolve garmin-mcp.<tailnet>.ts.net:443:$IP)
curl -s -w ' %{http_code}\n' "$URL/health" $R                      # {"status":"ok"} 200
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/mcp" $R     # 401

read -s T            # окремою командою: вставте токен, Enter; на екрані нічого не з'явиться
echo ${#T}           # 43
curl -s -X POST "$URL/mcp" $R \
  -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-06-18' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | python3 -c 'import sys, json; t = json.load(sys.stdin)["result"]["tools"]; print(len(t), [x["name"] for x in t])'
unset T                                                             # 7 інструментів
```

Доступ з tailnet напряму можна відкрити грантом у політиці — `{"src":["autogroup:member"],"dst":["tag:garmin-mcp"],"ip":["tcp:443"]}`, — але він **не потрібен**: Claude ходить через Funnel, а для перевірок вистачає `--resolve`.

Повна таблиця:

| Перевірка | Як | Очікувано |
|---|---|---|
| Health | `curl "$URL/health" $R` | 200, `{"status":"ok"}` |
| Без токена | `curl -X POST "$URL/mcp" $R` | 401 |
| Інструменти | `tools/list` вище | 7 (без `download_activity_fit`, D8 п. 5) |
| Реальні дані | у Claude: «мій сон за вчора» | реальні дані (перевіряє і токени Garmin, і impersonate) |
| Ззовні tailnet | `curl "$URL/health"` з телефона без Tailscale (мобільний інтернет) | 200 (це Funnel) |
| Політика перезапуску | `sudo docker inspect -f '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' garmin-mcp-garmin-mcp-1 garmin-mcp-tailscale-1`; `systemctl is-enabled docker` | обидва `unless-stopped`; `enabled` |
| Ребут | **не робити вручну** — це зупинить і сайт. Дочекатися нічного автоматичного ребуту (unattended-upgrades, 04:00, лише коли оновлення його вимагають), потім `uptime -s` і `curl "$URL/health" $R` | `uptime -s` — після 04:00; знову 200 |
| Перезапуск лише нашого стеку | `sudo docker compose -f deploy/docker/compose.yaml restart` (не `systemctl restart docker` — той перезапустить і сайт) | обидва знову `Up`, `garmin-mcp` (healthy) |
| Порт 8000 на хості | на сервері `sudo ss -ltn 'sport = :8000'` і `… ps` (стовпець PORTS) | порожньо: на хост нічого не опубліковано (порт слухає лише всередині контейнера) |
| Хост → контейнер | на сервері `IP=$(sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $(… ps -q garmin-mcp))`, потім `curl -s -w ' %{http_code}\n' "http://$IP:8000/health"` | 200 — **очікувано**: хост дістається до контейнера через bridge (див. «Як це влаштовано»); `/mcp` без токена — 401 |
| Мережа сайту → контейнер (необов'язково) | з будь-якого контейнера в мережі `realbaza-web`, де є `curl` чи `wget`: `sudo docker exec <контейнер> wget -qO- -T 5 "http://$IP:8000/health"` (або `curl -m 5 …`) | timeout: інші мережі Docker ізольовані від `garmin-mcp` |
| Окремий рестарт | `… restart tailscale`, через ~30 с `curl "$URL/health" $R`; `… ps` | 200; `garmin-mcp` не перезапускався і `(healthy)` |
| Порт 8000 на публічному IP | з Mac `nc -vz -w 5 <публічний-IP> 8000` | timeout / refused |
| Сайт | `curl -sI https://realbaza.com.ua \| head -1` | як і раніше (200) |
| Оновлення сайту | `systemctl list-timers realbaza-update.timer`; `journalctl -u realbaza-update --since "15 min ago" --no-pager \| tail` | таймер іде, запуски без помилок |
| Логи | `sudo docker compose -f deploy/docker/compose.yaml logs --tail=100` | без tracebacks; ні токена, ні `Authorization` у логах |
| Ліміт логів | `sudo docker inspect -f '{{.HostConfig.LogConfig}}' $(sudo docker compose -f deploy/docker/compose.yaml ps -q)` | для обох: `{json-file map[max-file:3 max-size:10m]}` |

Якщо Garmin віддає 403 навіть з `GARMIN_API_IMPERSONATE=1` — зупиніться (`sudo docker compose … down`) і поверніться на етап A (Mac + Funnel, [`mac-tailscale.md`](mac-tailscale.md)).

## 8. Конектор у claude.ai

claude.ai → **Customize → Connectors → Add custom connector**:

- Server URL: `https://garmin-mcp.<tailnet>.ts.net/mcp`, Name: `Garmin`;
- Sign-in method: **API key** (Claude показує його як «Detected»);
- поле API key: лише токен, **без** `Bearer` (токен — з менеджера паролів);
- **Send as: Authorization: Bearer**;
- додаткових заголовків не треба.

«No sign-in» + request header `Authorization` не працює: Claude відмовляє з «To send Authorization, choose 'API key' as the sign-in method» (перевірено 12.12.2026).

Конектор акаунта claude.ai працює у веб-версії, мобільному застосунку і Claude Desktop. Якщо лишився конектор етапу A — видаліть його.

**Claude Code (за бажанням).** Якщо Claude Code увійшов з тим самим акаунтом claude.ai, конектор з'являється в ньому сам. Окремо, локально:

```bash
read -s T            # окремою командою: вставте токен, Enter; нічого не відображається
echo ${#T}           # 43
claude mcp add --transport http garmin https://garmin-mcp.<tailnet>.ts.net/mcp --header "Authorization: Bearer $T"
unset T
```

Токен тоді лежить у конфігурації Claude Code на Mac відкритим текстом; без потреби не дублюйте.

## 9. Локальний stdio-сервер

Уже вимкнено в кроці 5.1 — до копіювання токенів, а не після: інакше Mac і сервер конкурували б за один refresh-токен. За D9 усі клієнти ходять у віддалений конектор; перевірте лише, що в Claude Desktop немає локального `garmin`, а є конектор із кроку 8.

## 10. Обслуговування

Усі команди — на сервері в `/opt/garmin-mcp`. У таблиці нижче `…` означає `sudo docker compose -f deploy/docker/compose.yaml`.

### Оновлення коду

```bash
cd /opt/garmin-mcp && git pull --ff-only
sudo docker compose -f deploy/docker/compose.yaml up -d --build
sudo docker image prune -f                # прибрати старі шари образу garmin-mcp
```

**Перше оновлення до версії з віджетом (D11):** спершу створіть `/var/lib/garmin-mcp/reports` (крок 5.3), навіть якщо віджет не вмикаєте, — без неї `up` впаде.

Оновлення образу Tailscale — змініть тег `tailscale/tailscale:v…` у `compose.yaml` (через PR), потім те саме `up -d`. Стан вузла лишається у volume.

### Віджет на iPhone (D11)

Потрібен код із `/widget`. Порядок важливий: тека — **до** `up`, інакше `garmin-mcp` не стартує («bind source path does not exist»).

1. На Mac: `uv run garmin-mcp-token` → менеджер паролів (запис «garmin-mcp widget token»). Це має бути **інший** токен, ніж `GARMIN_MCP_TOKEN`.
2. На сервері — тека звітів (якщо її ще немає, крок 5.3):

   ```bash
   sudo install -d -o 10001 -g 10001 -m 700 /var/lib/garmin-mcp/reports
   ```

3. `sudo nano /etc/garmin-mcp/env` → додайте два рядки (назви тренувань — як у Garmin, у порядку виконання, без лапок):

   ```ini
   GARMIN_WIDGET_TOKEN=<токен віджета з менеджера паролів>
   GARMIN_WIDGET_CYCLE=A1,B1,A2,B2
   ```

   `GARMIN_REPORT_DIR` уже задано в `compose.yaml`.
4. Оновіть код і перестворіть контейнер (`env_file` читається лише під час створення, `restart` його не перечитає):

   ```bash
   cd /opt/garmin-mcp && git pull --ff-only
   sudo docker compose -f deploy/docker/compose.yaml up -d --build --force-recreate garmin-mcp
   sudo docker compose -f deploy/docker/compose.yaml ps            # garmin-mcp: (healthy)
   ```

5. Перевірка з Mac (`URL` і `R` — з кроку 7):

   ```bash
   read -s W            # окремою командою: вставте токен віджета, Enter
   curl -s -w ' %{http_code}\n' "$URL/widget" $R -H "Authorization: Bearer $W"                  # JSON 200
   curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/mcp" $R -H "Authorization: Bearer $W"  # 401
   unset W
   ```

   503 з `login_required`, `rate_limited` чи `unavailable` — Garmin не відповів, а збереженого звіту ще немає.

У `/var/lib/garmin-mcp/reports/reports.json` лежать звіти за сьогодні і за вчора — **дані про здоров'я**; вміст у чат і на скриншоти не виводьте. Вимкнути віджет: приберіть обидва рядки з `/etc/garmin-mcp/env`, `up -d --force-recreate garmin-mcp`, потім `sudo rm /var/lib/garmin-mcp/reports/reports.json`. Саму теку лишіть: `compose.yaml` її монтує.

### Ротація токена доступу

1. На Mac: `uv run garmin-mcp-token` → менеджер паролів.
2. На сервері: `sudo nano /etc/garmin-mcp/env` → новий `GARMIN_MCP_TOKEN`; `sudo docker compose -f deploy/docker/compose.yaml up -d --force-recreate garmin-mcp` (`env_file` читається лише під час створення контейнера, `restart` його не перечитає).
3. Оновіть API key у конекторі (якщо не редагується — видаліть і додайте заново).
4. Старий токен → 401, новий → 200.

### Токени Garmin протухли / новий вхід на Mac

Інструменти повертають повідомлення з «run garmin-mcp-login». Тоді на Mac `uv run garmin-mcp-login`, повторіть крок 5.2 (той самий `install` перезапише файл) і нічого на Mac з цими токенами не запускайте (крок 5.1). Потім:

```bash
sudo docker compose -f deploy/docker/compose.yaml restart garmin-mcp
```

(Сервер і сам перечитує файл, якщо той змінився, — але restart скидає кеш і знімає сумніви.)

### Логи

```bash
sudo docker compose -f deploy/docker/compose.yaml logs -f garmin-mcp
sudo docker compose -f deploy/docker/compose.yaml logs --since 1h tailscale
```

Логи кожного контейнера обмежено 3 файлами по 10 МБ (`logging:` у `compose.yaml`): старіші рядки Docker видаляє, тож `logs --since` сягає назад лише настільки, наскільки вистачає цих файлів. Нові налаштування логів діють лише для перестворених контейнерів — `up -d` перестворює їх сам, коли конфігурація змінилася.

Уже за секунди після видачі сертифіката в логах `garmin-mcp` з'являються сканери: `/.env`, `/.git/HEAD`, `wp-admin` тощо, усі → 401. Ім'я вузла вони беруть із журналів Certificate Transparency. IP у кожному запиті — контейнера `tailscale` (172.x), а не сканера. Це очікувано. Лише справжній трафік:

```bash
sudo docker compose -f deploy/docker/compose.yaml logs --since 1h garmin-mcp | grep -vE '" 401$'
```

### Діагностика

| Симптом | Причина і що робити |
|---|---|
| `/health` ззовні не відповідає | `… ps`, `… logs tailscale`. Перевірте Machines в адмінці (вузол online?) і `… exec tailscale tailscale funnel status`. |
| Працює з tailnet, а ззовні — обрив TLS | Відоме для Funnel у контейнері після перепідключення до сервера координації Tailscale (tailscale#21114): `… restart tailscale` (`garmin-mcp` перезапускати не треба: у нього своя мережа). Якщо повторюється — userspace-режим як причину **не перевірено**; запасний варіант: `TS_USERSPACE: "false"`, `cap_add: [NET_ADMIN]`, `devices: [/dev/net/tun:/dev/net/tun]` у сервісі `tailscale`. |
| Funnel відповідає 502 | `tailscale` не дістає `http://garmin-mcp:8000`: `… ps` (`garmin-mcp` `healthy`?), `… logs garmin-mcp`; обидва сервіси мають бути в мережі `garmin-mcp` (`sudo docker network inspect garmin-mcp_garmin-mcp`); `… exec tailscale getent hosts garmin-mcp` має дати IP контейнера `garmin-mcp`, а не самого `tailscale` (інакше в `tailscale` знову `hostname: garmin-mcp`). |
| `000` з Mac у tailnet | MagicDNS веде на tailnet-IP вузла, а доступу до `tag:garmin-mcp` в учасників немає (свідомо). Перевіряйте з `--resolve` на IP з `dig @1.1.1.1` (крок 7) або з пристрою поза tailnet. |
| 401 | Немає заголовка або токен інший (у конекторі — API key без `Bearer`, Send as `Authorization: Bearer`); після зміни `/etc/garmin-mcp/env` — `up -d --force-recreate garmin-mcp`. |
| `garmin-mcp` перезапускається з кодом 2 | `GARMIN_MCP_TOKEN` відсутній чи коротший за 32 символи; або `GARMIN_WIDGET_TOKEN` короткий чи такий самий, як основний; або `GARMIN_WIDGET_CYCLE` порожній чи з повтором — `… logs garmin-mcp` називає змінну. |
| У логах `Could not save the reports` | Права на теку звітів: `sudo chown -R 10001:10001 /var/lib/garmin-mcp/reports`, тека 700. Віджет працює, але після перезапуску збереженого звіту не буде. |
| `Permission denied` на файлі токенів | `sudo chown -R 10001:10001 /var/lib/garmin-mcp/garminconnect`, тека 700, файл 600. |
| `up` падає: bind source path does not exist | Не створено `/var/lib/garmin-mcp/garminconnect` або `/var/lib/garmin-mcp/reports` — кроки 5.2 і 5.3. |
| 403 від Garmin | Перевірте `GARMIN_API_IMPERSONATE=1` в env і `--force-recreate`. Не допомогло — Garmin блокує IP: зупиніться, етап A. |
| 429 від Garmin (rate limit) | Зачекайте; коротші діапазони дат. **Не** «лікуйте» входом на сервері. |
| Вузол просить авторизацію знову | Зник volume `garmin-mcp_tailscale-state`: новий одноразовий ключ (крок 1.3) у `tailscale.env`, `up -d`; старий вузол видаліть в адмінці. |

## 11. Відкат

```bash
cd /opt/garmin-mcp
sudo docker compose -f deploy/docker/compose.yaml down          # з -v — ще й стерти стан вузла Tailscale
```

Потім в адмінці Tailscale: Machines → `garmin-mcp` → Remove; за бажанням — прибрати `tag:garmin-mcp` і його `nodeAttrs` з політики. Повністю прибрати сліди: `sudo rm -r /etc/garmin-mcp /var/lib/garmin-mcp /opt/garmin-mcp`.

Відкат не зачіпає нічого із сайту: окремий проєкт Compose, окрема мережа, окремий вузол Tailscale; `realbaza`, `cloudflared`, `realbaza-web` і `realbaza-update` не змінюються.

## Нотатка для репозиторію realbaza

У `realbaza/docs/HOSTING.md` треба дописати (окремою гілкою і PR **у тому репозиторії**; цей runbook його не змінює):

- на сервері живе `garmin-mcp`: `/opt/garmin-mcp`, `/etc/garmin-mcp`, `/var/lib/garmin-mcp`, проєкт Compose `garmin-mcp`, окремий вузол Tailscale `garmin-mcp` (`tag:garmin-mcp`, Funnel);
- він **порушує принцип «сервер не тримає даних»**: файл токенів Garmin. Після відновлення сервера з нуля токени треба знову скопіювати з Mac (крок 5), а вузлу Tailscale — новий ключ (крок 1.3);
- копія політики `deploy/tailscale-policy.hujson` має містити `tag:garmin-mcp` і його `nodeAttrs`.

## Що перевірено локально (12.12.2026, Mac, Docker 29.10.1)

- `docker build` — успішно, 19 с з кешем; образ 323 МБ на диску (72 МБ стиснуто), arm64 (на сервері збирається під x86 сам).
- Тестовий запуск з `--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true`, тимчасовим токеном і без токенів Garmin: `/health` → 200, `POST /mcp` без токена → 401, `tools/list` з токеном → 7 інструментів, процес від `uid=10001`, Docker HEALTHCHECK → `healthy`.
- `docker compose config` — валідний (з тимчасовими файлами змінних).
- Після переходу на окрему мережу Compose (12.12.2026, копія `compose.yaml` з тимчасовими файлами змінних, запущено лише сервіс `garmin-mcp`): з одноразового контейнера в тій самій мережі `http://garmin-mcp:8000/health` → 200 `{"status":"ok"}`, `POST /mcp` без токена (з `Host: garmin-mcp.tail0000.ts.net`) → 401 з `WWW-Authenticate: Bearer`; HEALTHCHECK → `healthy`; PORTS порожньо, `PortBindings` = `{}`; на порту 8000 Mac ніхто не слухає (`lsof` порожньо, `nc` → refused). Усе прибрано `down -v`.
- Ім'я `garmin-mcp` з контейнера `tailscale` (12.12.2026, копія `compose.yaml`, обидва сервіси, `tailscale` без ключа — чекає входу): з `hostname: garmin-mcp` `getent hosts garmin-mcp` у `tailscale` → його власний IP (172.22.0.2), `wget http://garmin-mcp:8000/health` → `Connection refused` (Funnel дав би 502); з `hostname: ts-garmin-mcp` → IP контейнера `garmin-mcp` (172.22.0.3), `/health` → 200 `{"status":"ok"}`. Одноразовий контейнер в іншій мережі Docker → `http://172.22.0.3:8000/health` → timeout. Усе прибрано `down -v`, образи видалено.
- Сам Funnel (проксі `tailscale serve` на `http://garmin-mcp:8000`) і реальні дані Garmin локально **не перевірялися** (немає ключа; токени не копіювались). Доступ хоста до IP контейнера на Mac не перевірити (Docker Desktop тримає bridge у віртуальній машині) — це перевірка кроку 7 на сервері.

## Джерела

- Параметри контейнера Tailscale (`TS_AUTHKEY`, `TS_HOSTNAME`, `TS_STATE_DIR`, `TS_USERSPACE` — увімкнено типово, без `/dev/net/tun`; `TS_AUTH_ONCE`; `TS_SERVE_CONFIG` — JSON для Serve і Funnel, при bind mount файла зміни не підхоплюються; `TS_EXTRA_ARGS`): https://tailscale.com/docs/features/containers/docker/docker-params
- Docker Compose із Tailscale-сайдкаром: https://tailscale.com/kb/1453/quick-guide-docker
- Формат `serve.json` з `${TS_CERT_DOMAIN}` і `AllowFunnel` (офіційні приклади Tailscale): https://github.com/tailscale-dev/docker-guide-code-examples ; підтримка Funnel у containerboot через `TS_SERVE_CONFIG` з v1.50: https://github.com/tailscale/tailscale/issues/6468
- Funnel: вимоги (MagicDNS, HTTPS, атрибут `funnel` у `nodeAttrs`), порти 443/8443/10000: https://tailscale.com/kb/1223/funnel
- Funnel у контейнері з userspace networking працює ззовні, відома проблема після перепідключення: https://github.com/tailscale/tailscale/issues/21114
- Auth keys (Reusable, Ephemeral, Pre-approved, Tags): https://tailscale.com/docs/features/access-control/auth-keys
- Теги, вимкнений key expiry для вузлів із тегом: https://tailscale.com/docs/features/tags
- HTTPS-сертифікати й публічний журнал Certificate Transparency: https://tailscale.com/docs/how-to/set-up-https-certificates
- uv у Docker (multi-stage, `--no-editable`, `UV_COMPILE_BYTECODE`, `UV_PYTHON_DOWNLOADS=0`): https://docs.astral.sh/uv/guides/integration/docker/
- Claude Code `claude mcp add --transport http … --header`, конектори claude.ai у Claude Code: https://code.claude.com/docs/en/mcp
- Custom connectors і request headers у Claude: https://support.claude.com/en/articles/11175166-about-custom-connectors-remote-mcp-servers
