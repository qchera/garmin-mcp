# Етап B: сервер на віртуальній машині Oracle Cloud Always Free

> **Відкладено.** Рішенням D9 (12.12.2026) етап B працює на VPS Hetzner — [`hetzner.md`](hetzner.md). Цей документ лишається на випадок, якщо Oracle знадобиться.

Runbook для етапу B з рішення D8 ([`docs/DECISIONS.md`](../DECISIONS.md)): `garmin-mcp --http` працює на VM (віртуальній машині) Oracle Cloud Infrastructure (OCI) з безкоштовного рівня Always Free як сервіс systemd (менеджер служб Linux), а назовні його виводить Tailscale Funnel — так само, як на Mac ([`mac-tailscale.md`](mac-tailscale.md)).

Перевірено за документацією станом на 11.12.2026; чого не вдалося перевірити — позначено **«не перевірено»**. Джерела — в кінці.

**Головне правило: ніколи не запускайте `garmin-mcp-login` на VM.** З березня 2026 Garmin обмежує частоту скриптових входів через SSO, часто для всього акаунта, а вхід з IP дата-центру — найризикованіший. Токени створюються лише на Mac і копіюються на VM.

## Чому HTTPS через Tailscale Funnel

Безкоштовні варіанти HTTPS без власного домену:

| Варіант | Адреса | Мінуси |
|---|---|---|
| **Tailscale Funnel на VM (рекомендовано)** | стабільна `https://<vm-name>.<tailnet>.ts.net` | Лише порти 443/8443/10000, обмежена пропускна здатність, beta. |
| Cloudflare named tunnel | стабільна, на вашому домені | Потрібен власний домен у Cloudflare DNS. |
| Cloudflare quick tunnel (`trycloudflare.com`) | випадкова, змінюється з кожним перезапуском `cloudflared` | URL у конекторі доведеться міняти після кожного перезапуску; для тестів, не для постійної роботи. |

Funnel дає одну стабільну адресу, сам видає й поновлює сертифікат і не потребує відкритих вхідних портів у хмарі.

## Що треба заздалегідь

- Акаунт Oracle Cloud (потрібна банківська картка для верифікації) і акаунт Tailscale.
- Mac з робочою копією, виконаним `uv sync` і свіжими токенами Garmin (`uv run garmin-mcp-login` вже зроблено).
- SSH-ключ на Mac (`ls ~/.ssh/id_ed25519.pub`; якщо немає — `ssh-keygen -t ed25519`).

## Always Free: що дають і чого остерігатися

- **Форми (shapes) VM:**
  - `VM.Standard.A1.Flex` (Arm, Ampere A1): 1 500 OCPU-годин і 9 000 ГБ-годин на місяць, тобто **2 OCPU і 12 ГБ RAM** на всі A1-машини разом (одна на 2 OCPU або дві по 1).
  - `VM.Standard.E2.1.Micro` (AMD): до двох машин; пам'яті мало (на образі Cloud Developer частину програм навіть не встановлено через це).
  - Для цього сервера вистачить A1 з 1 OCPU і 6 ГБ. Створювати машину треба в home region.
- Диск: 200 ГБ блочного сховища на все, мінімальний boot volume — 47 ГБ.
- Помилка «out of host capacity» означає, що вільних Always Free форм у регіоні тимчасово немає: спробуйте інший availability domain або пізніше.
- **Звільнення простою (idle reclaim).** Oracle може забрати Always Free машину, якщо за 7 днів одночасно: 95-й перцентиль CPU < 20 %, мережа < 20 %, пам'ять < 20 % (останнє — лише для A1). Цей сервер майже весь час простоює, тож під правило підпадає.
- **Як уникнути:** перевести акаунт на **Pay As You Go** (Billing → Upgrade). Always Free ресурси лишаються безкоштовними, а правило про простій, за листом Oracle, діє лише на акаунти «Always Free only». Цей лист цитує користувач на форумі Oracle; в офіційній документації формулювання про PAYG не знайшлося (**частково перевірено**). Після апгрейду поставте бюджет з оповіщенням (Billing → Budgets), наприклад 1 USD, щоб випадково не платити за щось поза Always Free.

## 1. Створити VM

У консолі OCI: **Compute → Instances → Create instance**.

1. Image: **Canonical Ubuntu 24.04** (для A1 — збірка aarch64; консоль підбирає її сама).
2. Shape: **Ampere → VM.Standard.A1.Flex**, 1 OCPU, 6 ГБ (позначка «Always Free-eligible»).
3. Networking: public subnet, з публічною IPv4 (потрібна для SSH під час налаштування).
4. SSH keys: вставте `~/.ssh/id_ed25519.pub`.
5. Create, дочекайтеся стану Running, скопіюйте Public IP.

### Ingress-правила (вхідний трафік)

Funnel сам встановлює вихідне з'єднання з Tailscale, тож **вхідні порти для сервера не потрібні**. Не відкривайте 8000, 80 чи 443.

- Типовий security list підмережі дозволяє вхідний TCP 22 (SSH) з `0.0.0.0/0`. **Networking → Virtual cloud networks → <ваша VCN> → Security Lists → Default → Ingress rules**: звузьте джерело для порту 22 до вашої IP (`<ваша-ip>/32`) або, коли запрацює Tailscale, ходіть по SSH через tailnet (`ssh ubuntu@<vm-name>`) і приберіть правило 22 зовсім.

```bash
ssh ubuntu@<public-ip>
sudo apt update && sudo apt -y upgrade
```

## 2. Tailscale і Funnel на VM

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up            # відкрийте показане посилання, увійдіть у свій tailnet
tailscale status
```

Funnel вмикаємо в кроці 7, коли сервер уже працює.

## 3. Користувач, `uv` і код

```bash
sudo useradd --system --create-home --home-dir /opt/garmin-mcp --shell /usr/sbin/nologin garmin-mcp
sudo chmod 750 /opt/garmin-mcp

# uv для всієї системи в /usr/local/bin
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh

sudo -u garmin-mcp -H git clone https://github.com/<owner>/garmin-mcp.git /opt/garmin-mcp/app
sudo -u garmin-mcp -H bash -c 'cd /opt/garmin-mcp/app && uv sync --frozen --no-dev'
sudo -u garmin-mcp -H /opt/garmin-mcp/app/.venv/bin/garmin-mcp --help
```

`uv` сам завантажить Python 3.12 (`.python-version`) у `/opt/garmin-mcp/.local/share/uv/python`. `curl_cffi` (для `GARMIN_API_IMPERSONATE`) має готові колеса для Linux aarch64 у `uv.lock`, компілювати нічого не треба.

## 4. Токени Garmin з Mac

На **Mac**:

```bash
scp ~/.garminconnect/garmin_tokens.json ubuntu@<public-ip>:/tmp/garmin_tokens.json
```

На **VM** — одразу перенести в закриту теку і стерти тимчасову копію:

```bash
sudo install -d -o garmin-mcp -g garmin-mcp -m 700 /opt/garmin-mcp/.garminconnect
sudo install -o garmin-mcp -g garmin-mcp -m 600 /tmp/garmin_tokens.json /opt/garmin-mcp/.garminconnect/garmin_tokens.json
shred -u /tmp/garmin_tokens.json
sudo ls -la /opt/garmin-mcp/.garminconnect      # drwx------ і -rw-------, власник garmin-mcp
```

Якщо Tailscale на обох машинах — можна копіювати через tailnet: `scp … ubuntu@<vm-name>:/tmp/…`.

**Не запускайте на VM `garmin-mcp-login`** — див. початок документа.

## 5. Токен доступу і файл змінних

На **Mac** (там, де менеджер паролів): `uv run garmin-mcp-token` і збережіть рядок. Можна той самий токен, що на етапі A, але краще новий.

На **VM**:

```bash
sudo install -d -o root -g root -m 700 /etc/garmin-mcp
sudo install -o root -g root -m 600 /dev/null /etc/garmin-mcp/env
sudoedit /etc/garmin-mcp/env
```

Вміст:

```ini
GARMIN_MCP_TOKEN=<вставте токен>
GARMIN_MCP_HOST=127.0.0.1
GARMIN_MCP_PORT=8000
GARMIN_API_IMPERSONATE=1
GARMINTOKENS=/opt/garmin-mcp/.garminconnect
```

- `GARMIN_API_IMPERSONATE=1` — на VM вмикаємо одразу: запити з IP дата-центрів Garmin може відхиляти з 403 через TLS-відбиток (python-garminconnect#444).
- `127.0.0.1` — сервер не слухає зовнішній інтерфейс; назовні лише Funnel.
- Файл читає systemd (від root) до того, як запустити процес від `garmin-mcp`, тож самому користувачу доступ до нього не потрібен. У unit-файлі секретів немає.

## 6. Сервіс systemd

```bash
sudo cp /opt/garmin-mcp/app/deploy/systemd/garmin-mcp.service.example /etc/systemd/system/garmin-mcp.service
sudo systemd-analyze verify /etc/systemd/system/garmin-mcp.service
sudo systemctl daemon-reload
sudo systemctl enable --now garmin-mcp
systemctl status garmin-mcp --no-pager
curl -s http://127.0.0.1:8000/health     # {"status":"ok"}
```

Шаблон: [`deploy/systemd/garmin-mcp.service.example`](../../deploy/systemd/garmin-mcp.service.example) — окремий користувач, `EnvironmentFile`, `Restart=on-failure`, `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`; писати можна лише в теку токенів (бібліотека переписує файл токенів при кожному оновленні). Сервіс запускає `.venv/bin/garmin-mcp` напряму, без `uv`, тож під час роботи нічого більше не пише. `sudo systemd-analyze security garmin-mcp` покаже оцінку захисту.

## 7. Funnel

```bash
sudo tailscale funnel --bg 8000          # https://<vm-name>.<tailnet>.ts.net/ → http://127.0.0.1:8000
tailscale funnel status
```

Як і на Mac: перший запуск може попросити ввімкнути HTTPS і Funnel у tailnet; лише порти 443/8443/10000; `--bg` переживає перезавантаження; вимкнути — `sudo tailscale funnel --https=443 off`. Ім'я машини (`<vm-name>`) можна змінити в адмін-консолі Tailscale (Machines → … → Edit machine name) до того, як додавати конектор.

## 8. Перевірка ззовні

З Mac (або з телефона):

```bash
URL=https://<vm-name>.<tailnet>.ts.net
curl -s "$URL/health"                                         # {"status":"ok"}
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/mcp"   # 401

read -s T
curl -s -X POST "$URL/mcp" \
  -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
unset T                                                        # 200 і JSON з serverInfo
```

Потім у Claude попросіть щось реальне (наприклад, сон за вчора) — це перевіряє і токени Garmin, і `GARMIN_API_IMPERSONATE`.

## 9. Конектор у Claude

Так само, як на етапі A ([`mac-tailscale.md`, крок 7](mac-tailscale.md#7-конектор-у-claude)), але з URL `https://<vm-name>.<tailnet>.ts.net/mcp`. Якщо конектор етапу A вже є — видаліть його і додайте новий (на Free дозволено лише один custom connector). Потім на Mac вимкніть Funnel і сервіс launchd.

## Обслуговування

### Ротація токена

1. На Mac: `uv run garmin-mcp-token` → менеджер паролів.
2. На VM: `sudoedit /etc/garmin-mcp/env` → новий `GARMIN_MCP_TOKEN`; `sudo systemctl restart garmin-mcp`.
3. Оновіть заголовок у конекторі (якщо не редагується — видаліть і додайте заново; **не перевірено**, див. етап A).
4. Старий токен → 401, новий → 200.

### Оновлення коду

```bash
sudo -u garmin-mcp -H bash -c 'cd /opt/garmin-mcp/app && git pull --ff-only && uv sync --frozen --no-dev'
sudo systemctl restart garmin-mcp
curl -s http://127.0.0.1:8000/health
```

Якщо змінився шаблон unit-файлу — скопіюйте його знову і `sudo systemctl daemon-reload`.

### Логи

```bash
journalctl -u garmin-mcp -f                    # наживо
journalctl -u garmin-mcp --since "1 hour ago"
```

Ні токен, ні заголовок `Authorization` у лог не потрапляють.

### Токени Garmin прострочились

Інструменти повертають повідомлення з «run garmin-mcp-login». Тоді:

1. На **Mac**: `uv run garmin-mcp-login` (пароль і MFA).
2. Скопіюйте файл заново (крок 4) і `sudo systemctl restart garmin-mcp`.

Бібліотека оновлює токени сама і пише їх у файл на VM; копія на Mac від цього не змінюється. Чи впливає оновлення токенів на одній машині на копію на іншій — **не перевірено**. Якщо Mac (stdio) і VM почнуть по черзі вимагати повторний вхід, користуйтеся сервером лише з VM.

### Діагностика

| Симптом | Причина і що робити |
|---|---|
| `/health` ззовні не відповідає | `systemctl status garmin-mcp`, `tailscale funnel status`, `tailscale status`. Перевірте, чи VM не зупинена в консолі OCI (reclaim). |
| 401 | Немає заголовка або токен інший; після зміни `/etc/garmin-mcp/env` — `systemctl restart`. |
| Сервіс перезапускається з кодом 2 | `GARMIN_MCP_TOKEN` відсутній, короткий (< 32 символів) чи неправильний порт — див. `journalctl -u garmin-mcp`. |
| `Permission denied` на файлі токенів | Власник і права: `sudo chown -R garmin-mcp:garmin-mcp /opt/garmin-mcp/.garminconnect`, тека 700, файл 600; шлях збігається з `GARMINTOKENS` і `ReadWritePaths`. |
| Garmin 403 | Перевірте `GARMIN_API_IMPERSONATE=1` у `/etc/garmin-mcp/env` і перезапуск. Якщо не допомогло — Garmin блокує IP; тимчасово поверніться на Mac (етап A). |
| Garmin 429 (rate limit) | Зачекайте; коротші діапазони дат. **Не** намагайтеся «полагодити» входом на VM. |
| «run garmin-mcp-login» | Див. «Токени Garmin прострочились». |
| VM зникла / зупинена | Reclaim простою: див. Always Free вище, перейдіть на Pay As You Go. |

## Джерела

- Always Free: форми, 1 500 OCPU-год / 9 000 ГБ-год = 2 OCPU і 12 ГБ, 200 ГБ дисків, правило простою, «out of host capacity»: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- Лист Oracle про reclaim лише для «Always Free customers only» і PAYG як вихід (переказ користувача на форумі): https://community.oracle.com/customerconnect/discussion/672339/trying-to-upgrade-to-pay-as-you-go-from-free-tier-but-unable-to-change-billing-country
- Tailscale Funnel, вимоги й обмеження: https://tailscale.com/kb/1223/funnel
- Команда `tailscale funnel`, `--bg`: https://tailscale.com/kb/1311/tailscale-funnel
- Funnel на всіх планах: https://tailscale.com/docs/features/tailscale-funnel.md
- Cloudflare quick vs named tunnel: https://developers.cloudflare.com/sandbox/api/tunnels , https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/get-started/tunnel-useful-terms
- Custom connectors і request headers у Claude: https://support.claude.com/en/articles/11175166-about-custom-connectors-remote-mcp-servers , https://claude.com/docs/connectors/custom/remote-mcp
