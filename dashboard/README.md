# Omni Dashboard для delta-farmer

Web-панель керування багатьма Omni accounts навколо **незміненого** торгового engine delta-farmer.
Dashboard — це control/orchestration layer: він запускає/зупиняє процеси engine, показує стан і
керує конфігурацією. Торгової логіки в dashboard немає. Депозит з гаманця в Omni запускає тільки
оператор кнопкою (функція `deposit` engine); withdrawals немає.

- Архітектура і audit: [docs/architecture.md](../docs/architecture.md)
- Безпека: [docs/security.md](../docs/security.md)
- Deployment на VPS: [docs/deployment.md](../docs/deployment.md)
- Щоденна робота: [docs/operations.md](../docs/operations.md)
- Проблеми: [docs/troubleshooting.md](../docs/troubleshooting.md)

## Як це працює (коротко)

```text
Browser ──HTTPS──► Caddy ──► FastAPI backend ──► workers: python -m apps.omni -c runtime/workers/<група>.toml trade
                                  │                        (1 група = 1 process, 2–5 accounts, що хеджують одна одну)
                                  ├─ SQLite: accounts (ключі/proxy зашифровані), групи, версії strategy, події
                                  └─ monitoring: OmniClient engine → balance / positions / PnL кожні ~60s
```

- **Група = worker.** Engine не торгує одним account: він відкриває протилежні позиції на 2–5 accounts групи. START/STOP/RESTART account діє на всю його групу.
- **STOP = SIGINT** (як Ctrl-C). Engine сам закриває позиції (`close_all`) і завершується.
- **Після deploy і після будь-якого restart усі workers STOPPED.** Live trading запускається тільки кнопкою START із підтвердженням summary.

## Встановлення

### VPS (production)

Покроково див. [docs/deployment.md](../docs/deployment.md). Коротко:

```bash
git clone <this repo> /opt/omni && cd /opt/omni
cd deploy && cp .env.example .env && chmod 600 .env && nano .env
docker compose build
docker compose run --rm app python -m dashboard hash-password   # → DASH_ADMIN_PASSWORD_HASH (кожен $ → $$)
docker compose up -d
```

### Локальна розробка

Потрібні `uv` (Python 3.14 він поставить сам) і Node 20+.

```bash
uv sync --locked --all-groups
cd dashboard/web && npm ci && npm run build && cd ../..
export DF_CONFIG_PASSWORD='dev-only-password' DASH_COOKIE_SECURE=0
uv run python -m dashboard create-user admin
uv run python -m dashboard serve --port 8000        # http://127.0.0.1:8000
# frontend з hot reload (проксить /api на :8000):
cd dashboard/web && npm run dev
```

Перевірки:

```bash
uv run ruff check . && uv run ruff format --check . && uv run ty check && uv run pytest
cd dashboard/web && npm run lint && npm run typecheck && npm run build
docker build -f deploy/Dockerfile --target test .   # повний прогін на Linux (включно з POSIX-сигналами)
```

## Environment variables

| Змінна | Обов'язкова | Опис |
|---|---|---|
| `DF_CONFIG_PASSWORD` | так | Master password шифрування (той самий механізм, що `config encrypt` у delta-farmer). Зберігати окремо від backup. |
| `DOMAIN` | так (compose) | Домен для HTTPS (Caddy). |
| `DASH_ADMIN_USER`, `DASH_ADMIN_PASSWORD_HASH` | для першого входу | Створюють користувача, якщо таблиця users порожня. |
| `DASH_COOKIE_SECURE` | ні (1) | `0` лише для локального http. |
| `DASH_MONITOR` / `DASH_MONITOR_INTERVAL` | ні (1 / 60) | Monitoring balances/positions; інтервал на account у секундах. |
| `DASH_PROFILE_INTERVAL` | ні (1800) | Realized PnL / volume / points. |
| `DASH_STOP_TIMEOUT` | ні (300) | Скільки чекати завершення worker після SIGINT, потім kill. |
| `DASH_MAX_RESTARTS`, `DASH_RESTART_BACKOFF`, `DASH_RESTART_WINDOW` | ні (3, 60, 3600) | Політика auto-restart після crash. |
| `DASH_SESSION_TTL`, `DASH_LOGIN_MAX_ATTEMPTS`, `DASH_LOGIN_WINDOW` | ні | Sessions і rate limit входу. |
| `DASH_EVENTS_DAYS` | ні (30) | Скільки днів зберігати Activity. |
| `LOGURU_LEVEL` | ні (DEBUG) | Рівень логів workers. |

Workers завжди отримують `DF_TELEMETRY=0` і `DF_NO_UPDATE_NOTIFIER=1`.

## Secrets і database

- SQLite `data/dashboard.db`: private keys, proxy і captcha_key зберігаються **тільки** як `enc:…` (Fernet + PBKDF2-SHA256 480k, код `lib/crypto.py`).
- Worker config `runtime/workers/<група>.toml` (права 0600) містить ті самі `enc:` значення. Engine розшифровує їх при старті через `DF_CONFIG_PASSWORD`.
- API ніколи не повертає ключі чи proxy credentials. Proxy показується як `http://host:port auth`.

## Операції

| Дія | Де |
|---|---|
| Add account | Accounts → **+ Add Account** (Name, Private Key, Proxy, Enabled). Після Save: validate → encrypt → save → test proxy → Omni login → verify. |
| Add / змінити proxy | Accounts → **Edit** → поле Proxy (порожнє = не змінювати). Формати: `http://user:pass@host:port` або `host:port:user:pass`. |
| Test proxy | Accounts → **Test** (proxy + Omni) або **TEST ALL PROXIES**. |
| Група | Accounts → «Групи» → **+ Група** → **Accounts** (порядок: перший = prime при `first_as_prime`). |
| Start / Stop / Restart account | Кнопки в рядку account (діють на групу) або в рядку групи. |
| Selected | Відмітьте accounts → START / STOP / RESTART / CLOSE SELECTED. |
| Start / Stop / Restart all | Overview → START ALL / STOP ALL / RESTART ALL. |
| Close account | **CLOSE** у рядку account або позиції → ввести `CLOSE`. |
| Close all | Overview → **CLOSE ALL** → preview → ввести `CLOSE ALL` → прогрес по кожному account з перевіркою. |
| Deposit | Accounts → **Deposit** (або обрати кілька → DEPOSIT SELECTED) → «Довнести до балансу» або «Фіксована сума» → Порахувати → ввести `DEPOSIT`. По черзі, пауза 2–4 хв, помилка зупиняє чергу без повторів. |
| Telegram | Settings → Telegram сповіщення: bot token (від @BotFather), chat ID, категорії (угоди, тривоги, помилки, START/STOP, CLOSE/депозити, вхід у dashboard), зведення раз на N годин → «Надіслати тест». Повідомлення шле dashboard (з назвою групи), а не workers. |
| Strategy | Strategy → змінити → live validation (моделі engine) → **Save / Apply** (diff + нова версія) або **Apply & Restart**. |
| Rollback strategy | Strategy → Версії → **Rollback → редактор** → Save / Apply. |
| Captcha key | Settings → Cloudflare solver. |
| Backup / restore | `deploy/scripts/backup.sh`, `deploy/scripts/restore.sh` (див. docs/operations.md). |
| Upgrade | docs/deployment.md → «Оновлення». |

## Стартова strategy

Взята з перевіреного конфігу: `leverage=10`, `symbols=[US100S, US500S, XAUS, XAGS]`,
`symbols_per_trade=1`, `market_hours=strict`, `trade_size_pct=0.85`, `trade_duration=3h–4h`,
`trade_cooldown=10m–16m`, `first_as_prime=false` (у конфігу `first_as_main`, це legacy-назва того самого параметра).

`pnl_limit=0.2` **не перенесено**: у цій версії engine (v0.10.1) такого параметра немає, автор видалив його в commit `66c8898`.
Діють defaults engine: `position_roi_limit=0.8`, `combined_roi_limit=0.1`. Змінити їх можна на сторінці Strategy.

## Зміни в коді delta-farmer

Торгову логіку не змінено. Є два маленькі узгоджені patch-і:

1. `lib/models.py`: `AccountConfig.proxy` розшифровує `enc:` так само, як `privkey`.
2. `lib/cli.py`: перший SIGTERM обробляється як Ctrl-C (cancel → `close_all`), другий завершує процес одразу.
