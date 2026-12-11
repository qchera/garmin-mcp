# Етап A: сервер на Mac за Tailscale Funnel

Runbook для етапу A з рішення D8 ([`docs/DECISIONS.md`](../DECISIONS.md)): `garmin-mcp --http` працює на Mac власника як сервіс launchd (системний менеджер фонових процесів macOS), а Tailscale Funnel (функція Tailscale, що відкриває локальний порт в інтернет за HTTPS) дає йому публічну адресу `https://<mac-name>.<tailnet>.ts.net`. Claude підключається до неї як custom connector з токеном у заголовку.

Перевірено за документацією станом на 11.12.2026; чого не вдалося перевірити — позначено **«не перевірено»**. Джерела — в кінці.

## Що треба заздалегідь

- macOS 13 (Ventura) або новіший, Homebrew, `uv` у `/opt/homebrew/bin/uv` (`which uv`).
- Робоча копія репозиторію і виконаний `uv sync`.
- Токени Garmin уже є: ви один раз виконали `uv run garmin-mcp-login` (файл `~/.garminconnect/garmin_tokens.json`).
- Акаунт Tailscale. Funnel доступний на всіх планах, зокрема безкоштовному Personal; функція в статусі beta.
- Tailscale на Mac з CLI `tailscale` у `PATH`. **Варіант застосунку має значення:**
  - таблиця варіантів у документації Tailscale каже, що Funnel працює лише в open-source варіанті `tailscaled` (без GUI; Homebrew: `brew install tailscale`, потім `sudo brew services start tailscale`);
  - сторінка Funnel водночас каже, що *пересилання порту* працює й у варіантах з App Store та Standalone, а лише роздача файлів і тек потребує open-source варіанта.
  - Документи суперечать одне одному (**не перевірено**, який варіант правий). Почніть з того, що вже встановлено; якщо `tailscale funnel` відмовляє — перейдіть на `tailscaled`. Не ставте одночасно App Store і Standalone.
- Mac не має засинати (див. «Сон Mac» нижче).

## 1. Окрема робоча копія для сервісу

launchd запускає код з тієї теки, яку вказано в обгортці. Якщо це ваша робоча копія для розробки, то `git switch` на іншу гілку змінює код, який обслуговує Claude, просто під час роботи. Краще тримати для сервісу окрему копію на `main`:

```bash
# варіант 1: окремий клон
git clone https://github.com/<owner>/garmin-mcp.git ~/services/garmin-mcp
# варіант 2: worktree з основної копії (гілка main не може бути одночасно відкрита у двох worktree)
git -C /Users/qchera/PycharmProjects/garmin-mcp worktree add ~/services/garmin-mcp main

uv sync --directory ~/services/garmin-mcp
```

Далі в обгортці замініть `/Users/qchera/PycharmProjects/garmin-mcp` на шлях цієї копії. Якщо лишаєте робочу копію — пам'ятайте: перемкнули гілку → перезапустіть сервіс і перевірте, що саме тепер працює.

## 2. Токен доступу і файл змінних

```bash
mkdir -p ~/.config/garmin-mcp && chmod 700 ~/.config/garmin-mcp
cd ~/services/garmin-mcp            # або ваша робоча копія
uv run garmin-mcp-token             # друкує 43 випадкові символи
```

Збережіть токен у менеджер паролів. Створіть файл змінних з правами 600 (`umask` робить файл закритим одразу, ще до запису):

```bash
( umask 077; cat > ~/.config/garmin-mcp/env <<'EOF'
GARMIN_MCP_TOKEN=<вставте токен>
GARMIN_MCP_HOST=127.0.0.1
GARMIN_MCP_PORT=8000
EOF
)
ls -l ~/.config/garmin-mcp/env      # має бути -rw-------
```

- `GARMIN_MCP_HOST=127.0.0.1` — сервер слухає лише локально; назовні його виводить тільки Funnel.
- `GARMIN_API_IMPERSONATE` на Mac не потрібен: 403 від Garmin буває з IP дата-центрів, не з домашнього.
- `GARMINTOKENS` не задаємо: типова тека `~/.garminconnect` — та сама, куди пише `garmin-mcp-login`.
- Секрети — лише в цьому файлі. Не в plist, не в репозиторії, не в shell history.

## 3. Обгортка, що читає файл змінних

`~/.config/garmin-mcp/run.sh` — plist запускає саме її:

```bash
cat > ~/.config/garmin-mcp/run.sh <<'EOF'
#!/bin/zsh
# Loads secrets from a 600 file, then runs the HTTP server. Started by launchd.
set -euo pipefail
ENV_FILE="$HOME/.config/garmin-mcp/env"
if [[ "$(stat -f %Lp "$ENV_FILE")" != "600" ]]; then
  echo "run.sh: $ENV_FILE must be mode 600" >&2
  exit 1
fi
set -a
source "$ENV_FILE"
set +a
exec /opt/homebrew/bin/uv run --directory /Users/qchera/PycharmProjects/garmin-mcp garmin-mcp --http
EOF
chmod 700 ~/.config/garmin-mcp/run.sh
```

Шлях у `--directory` замініть на копію з кроку 1. Токен з `garmin-mcp-token` містить лише `A-Z a-z 0-9 _ -`, тож `source` читає його без лапок.

## 4. Сервіс launchd

```bash
mkdir -p ~/Library/Logs/garmin-mcp
cp ~/services/garmin-mcp/deploy/launchd/com.qchera.garmin-mcp.plist.example \
   ~/Library/LaunchAgents/com.qchera.garmin-mcp.plist
plutil -lint ~/Library/LaunchAgents/com.qchera.garmin-mcp.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.qchera.garmin-mcp.plist
launchctl print gui/$(id -u)/com.qchera.garmin-mcp | grep -E 'state|pid|last exit'
curl -s http://127.0.0.1:8000/health    # {"status":"ok"}
```

Шаблон: [`deploy/launchd/com.qchera.garmin-mcp.plist.example`](../../deploy/launchd/com.qchera.garmin-mcp.plist.example) — `RunAtLoad`, `KeepAlive`, `ThrottleInterval` 30 с, логи в `~/Library/Logs/garmin-mcp/`. Це LaunchAgent: працює, доки ви залогінені в macOS (екран можна заблокувати, але не виходити з облікового запису).

Керування:

```bash
launchctl kickstart -k gui/$(id -u)/com.qchera.garmin-mcp   # перезапуск
launchctl bootout   gui/$(id -u)/com.qchera.garmin-mcp      # зупинити і вивантажити
```

## 5. Funnel

```bash
tailscale status                      # Mac у tailnet
tailscale funnel --bg 8000            # https://<mac-name>.<tailnet>.ts.net/ → http://127.0.0.1:8000
tailscale funnel status
```

- Під час першого запуску CLI може попросити ввімкнути HTTPS-сертифікати і Funnel у tailnet (відкриє посилання в адмін-консоль). Сертифікат Let's Encrypt для `*.ts.net` Tailscale видає і поновлює сам; MagicDNS має бути ввімкнено.
- Funnel слухає лише порти **443, 8443, 10000**; без `--https` це 443. Лише TLS. Пропускна здатність обмежена і не налаштовується.
- `--bg` зберігає налаштування: після перезавантаження Mac або `tailscale down`/`up` Funnel відновлюється сам. Без `--bg` він живе, доки відкрито термінал.
- Вимкнути: `tailscale funnel --https=443 off` (або `tailscale funnel reset` — скидає всі налаштування serve/funnel).

## 6. Перевірка ззовні

Найкраще з телефона без Tailscale або з іншої мережі:

```bash
URL=https://<mac-name>.<tailnet>.ts.net
curl -s "$URL/health"                                   # {"status":"ok"}
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/mcp"   # 401 (без токена)

read -s T                                               # окремо: вставте токен, Enter; нічого не відображається
echo ${#T}                                              # 43
curl -s -X POST "$URL/mcp" \
  -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
unset T                                                 # 200 і JSON з serverInfo
```

## 7. Конектор у Claude

1. Claude (веб або Desktop) → **Customize → Connectors** → **+ Add** → **Add custom connector**. (Team/Enterprise: це робить Owner у **Organization settings → Connectors**.)
2. Name: `Garmin`. URL: `https://<mac-name>.<tailnet>.ts.net/mcp` — з `/mcp` на кінці.
3. Sign-in method: **API key** (Claude показує його як «Detected»).
4. Поле API key: лише токен, **без** `Bearer`. **Send as: Authorization: Bearer**. Додаткових заголовків не треба.
5. **Add**. Увімкніть конектор у чаті або в проєкті «Health».

Варіант «No sign-in» + request header `Authorization` не працює: Claude відмовляє з «To send Authorization, choose 'API key' as the sign-in method» (перевірено 12.12.2026 на розгортанні Hetzner).

План: custom connectors доступні на Free, Pro, Max, Ultra, Team, Enterprise; на Free — **лише один** custom connector. Pro не обов'язковий.

## Обслуговування

### Ротація токена

1. `uv run garmin-mcp-token` → новий рядок у менеджер паролів.
2. Замініть `GARMIN_MCP_TOKEN` у `~/.config/garmin-mcp/env`, перезапустіть: `launchctl kickstart -k gui/$(id -u)/com.qchera.garmin-mcp`.
3. Оновіть API key у конекторі. Claude не показує збережене значення; за стороннім описом, налаштування автентифікації після збереження не редагуються — тоді видаліть конектор і додайте заново (**не перевірено** в офіційній документації).
4. Перевірте: старий токен → 401, новий → 200.

### Оновлення коду

```bash
cd ~/services/garmin-mcp
git switch main && git pull --ff-only
uv sync
launchctl kickstart -k gui/$(id -u)/com.qchera.garmin-mcp
curl -s http://127.0.0.1:8000/health
```

### Логи

```bash
tail -f ~/Library/Logs/garmin-mcp/stderr.log
launchctl print gui/$(id -u)/com.qchera.garmin-mcp | grep -E 'state|last exit'
```

Сервер не пише в лог ні токен, ні заголовок `Authorization`. Файли логів ростуть без ротації — час від часу очищайте їх (`: > ~/Library/Logs/garmin-mcp/stderr.log`).

### Сон Mac

Сплячий Mac не відповідає, і конектор в Claude падає з помилкою з'єднання.

- Mac на живленні: **System Settings → Battery → Options → «Prevent automatic sleeping on power adapter when the display is off»** (на настільних Mac — **Energy**). Точна назва пункту залежить від версії macOS (**не перевірено** для поточної).
- Або тимчасово: `caffeinate -s` у терміналі (не дає системі заснути, поки працює від мережі, до Ctrl+C).
- Закрита кришка ноутбука без зовнішнього монітора однаково приспить Mac.

### Діагностика

| Симптом | Причина і що робити |
|---|---|
| `/health` ззовні не відповідає | Mac спить, сервіс не запущений (`launchctl print …`) або Funnel вимкнено (`tailscale funnel status`). Свіжа адреса `*.ts.net` може з'явитися в DNS не одразу. |
| 401 | Немає заголовка або токен інший: у конекторі — API key без `Bearer`, Send as `Authorization: Bearer`; перевірте значення в `env`; після зміни `env` — перезапуск. |
| Сервіс щоразу виходить з кодом 2 | `GARMIN_MCP_TOKEN` немає або коротший за 32 символи, чи неправильний порт; текст — у `stderr.log`. |
| Інструмент: «run garmin-mcp-login» | Токени Garmin відсутні або прострочені. У терміналі на Mac: `uv run garmin-mcp-login` (пароль і MFA). Сервер підхопить новий файл сам, без перезапуску. |
| Garmin 403 | На домашньому IP малоймовірно. Якщо буде — додайте `GARMIN_API_IMPERSONATE=1` в `env` і перезапустіть. |
| Garmin 429 (rate limit) | Garmin обмежує частоту запитів. Зачекайте (хвилини–години), просіть у Claude коротші діапазони дат. Не повторюйте `garmin-mcp-login` у циклі: ліміт входів буває на весь акаунт. |

## Перехід на етап B

Коли запрацює VM ([`oracle-vm.md`](oracle-vm.md)): вимкніть Funnel на Mac (`tailscale funnel --https=443 off`), вивантажте сервіс (`launchctl bootout …`) і замініть URL у конекторі — адреса VM буде іншою (`<vm-name>.<tailnet>.ts.net`).

## Джерела

- Tailscale Funnel, вимоги й обмеження (порти 443/8443/10000, TLS, bandwidth, варіанти macOS): https://tailscale.com/kb/1223/funnel
- Funnel доступний на всіх планах, beta: https://tailscale.com/docs/features/tailscale-funnel.md
- Команда `tailscale funnel`, `--bg`, поведінка після перезавантаження: https://tailscale.com/kb/1311/tailscale-funnel
- Варіанти Tailscale для macOS (таблиця, рядок Funnel): https://tailscale.com/kb/1065/macos-variants
- Custom connectors, плани, ліміт для Free: https://support.claude.com/en/articles/11175166-about-custom-connectors-remote-mcp-servers
- Request headers (No sign-in, значення як є, Required, до 4 заголовків; для `Authorization` UI вимагає sign-in method «API key» — крок 7): https://claude.com/docs/connectors/custom/remote-mcp
- Сторонній опис («auth settings не редагуються після збереження»): https://www.scrapeless.com/en/blog/claude-ai-scrapeless-connector
