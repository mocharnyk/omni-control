# Omni Multi-Account Dashboard — Architecture & Audit (Phase 1)

> Audited version: `delta-farmer v0.10.1` (commit `9daaaae`). Only Omni is in scope.
> Nothing in this document requires rewriting the existing trading engine.

## 0. Ухвалені рішення (після audit)

| Питання | Рішення |
|---|---|
| Worker | 1 група (2–5 accounts, або більше з `group_size`) = 1 process `apps/omni.py -c runtime/workers/<група>.toml trade`. Топологію груп задає оператор у dashboard. |
| Proxy шифрування | Patch у `lib/models.py`: `proxy` розшифровує `enc:` так само, як `privkey`. |
| SIGTERM | Patch у `lib/cli.py`: перший SIGTERM = Ctrl-C (cleanup), другий = негайний вихід. Dashboard зупиняє workers через SIGINT. |
| Cloudflare solver | Поки shared (автор). Settings → власний Astrum `captcha_key`, передається workers через env `CAPTCHA_KEY`. У TOML його не кладемо, бо engine не розшифровує `captcha_key` з TOML (upstream-баг). |
| Telemetry | Вимкнена: `DF_TELEMETRY=0` для всіх workers і в image. |
| Стартова strategy | Перевірений конфіг: leverage 10, US100S/US500S/XAUS/XAGS, symbols_per_trade 1, market_hours strict, trade_size_pct 0.85, duration 3h–4h, cooldown 10m–16m, first_as_prime false. `pnl_limit` у v0.10.1 не існує, тому не переноситься (діють defaults `position_roi_limit` / `combined_roi_limit`). |
| Stack | FastAPI + SQLite (WAL) + React/TS/Vite + SSE + Caddy + Docker Compose. |
| README | `dashboard/README.md` (у repo вже є `readme.md`). |

---

## 1. Current architecture (як є зараз)

```text
apps/omni.py            CLI entrypoint (thin): parses command, builds OmniClient per account
   │
   ├── lib/cli.py       argparse, config/encrypt, login, proxy, clean, supporter banner, telemetry
   ├── lib/crypto.py    Fernet + PBKDF2 encryption of `privkey` / `captcha_key` in TOML
   ├── lib/models.py    AccountConfig (name, privkey, proxy, cex_addr, enabled)
   ├── strategy/        exchange-agnostic engine: runner → DeltaStrategy (cycle) → DeltaTrade
   └── clients/omni.py  OmniClient: auth, Cloudflare, balance, quotes, orders, positions
          └── lib/http.py (curl_cffi, chrome impersonation, per-account proxy, cookie pickle)
          └── lib/unwaf_cf.py (Cloudflare JSD solver + Managed Challenge via Astrum/gateway)
```

- Один **process** = одна CLI-команда = один config file (`-c configs/omni.toml`).
- Стан між запусками — лише файли: `.cache/omni_<addr>_http.pkl` (cookies: `vr-token`, `cf_clearance`), `.cache/omni_<addr>_*.pkl` (stats cache), `~/.local/share/delta-farmer/support.db` (supporter ledger).
- Бази даних, API, daemon, signal handling — **немає**. Авторський deployment: `make deploy` (git push + rsync `configs/` + `uv sync`) і `make ssh` → `tmux`.

## 2. Відповіді на 20 питань audit

| # | Питання | Факт з коду |
|---|---------|-------------|
| 1 | Як запускається Omni | `uv run apps/omni.py [-c cfg] <command>`; commands: `trade [POOL]`, `close`, `positions`, `info`, `stats`, `login [--force]`, `proxy`, `addrs`, `competition [--join]`, `deposit`, `withdraw`, `move`, `config new/encrypt/decrypt`, `clean`, `license`. |
| 2 | Як зберігаються accounts | `[[accounts]]` у TOML → `AccountConfig{name, privkey: SecretStr, proxy: str\|None, cex_addr, enabled=True}`. Імена мають бути унікальні. |
| 3 | Як задаються private keys | `privkey = "..."` (hex EVM key) у TOML; `utils.parse_eth_key` → `eth_account.Account`. |
| 4 | Як шифруються | `lib/crypto.py`: PBKDF2-HMAC-SHA256 (480 000 iters, 16-byte random salt per value) → Fernet. Формат `enc:<b64(salt+token)>`. Пароль з `DF_CONFIG_PASSWORD` (підтримує `b64:`) або з `getpass`. Шифруються тільки `privkey` і `captcha_key` (+ telegram `token`). Розшифрування — pydantic validator `AccountConfig.decrypt_privkey` при завантаженні config. |
| 5 | Як задаються proxies | `proxy = "http://user:pass@host:port"` або `host:port:user:pass` (`lib/http.parse_proxy` конвертує в `http://`). **Proxy не шифрується** — лежить plaintext у TOML. |
| 6 | Як перевіряється proxy | `proxy` command → `lib/proxy._check_proxy`: GET `https://api.ipify.org` через proxy, показує IP / latency / error. Дедуп за URL. Не перевіряє доступ до Omni. |
| 7 | Як працює login | GET app page + `/banner` (CF warm-up) → `POST /auth/generate_signing_data` → `personal_sign` текстового повідомлення (`omni.variational.io wants you to…`) → `POST /auth/login` → cookie `vr-token`. Cookies пишуться в `.cache/omni_<addr>_http.pkl` (FileLock). `_call` автоматично перелогінюється на 401. `login` під `@locked`. |
| 8 | Balances | `GET /portfolio?compute_margin=true` → `res["balance"]` (ttl_cache 5s). Інші поля відповіді кодом не парсяться (available/margin — **невідомо**, не вигадувати). |
| 9 | Positions | `GET /positions` → `position_info.{instrument.underlying, qty (signed), avg_entry_price}`. `Position.unrealized_pnl` для Omni **не заповнюється**; mark price береться окремо `get_price()` (indicative quote); liquidation price у коді **відсутня**. |
| 10 | PnL | (a) runtime: balance-derived `Δ` і `Total P/L` в логах кожного циклу; (b) unrealized: рахується з entry vs mark (`print_positions`, `DeltaTrade.state`); (c) realized lifetime: `/leaderboard/v2` `self.pnl` (`info` → Burn = −pnl); (d) по періодах: `/transfers` типів `funding` + `realized_pnl` (`stats`). |
| 11 | Відкриття | RFQ-модель: `POST /quotes/indicative` → `POST /orders/new/market {quote_id, side, max_slippage 0.5%}`; або `POST /orders/new/limit` (якщо `use_limit`, тільки lead leg). Leverage: `/settlement_pools/set_leverage` (1..50). |
| 12 | Закриття | `close_position` / `close_all_positions`: indicative quote → `POST /quotes/accept {is_reduce_only: true, max_slippage 0.1%}`; `cancel_all_orders` → `/orders/cancel` для pending. `strategy.execution.close_all` — 3 спроби з backoff, ніколи не raise. |
| 13 | Зупинка trading | Тільки через **SIGINT / Ctrl-C**: `asyncio.run` cancel → `CancelledError` у `DeltaStrategy.run` → `close_all` → exit. Повторний SIGINT = force exit без cleanup. **SIGTERM не обробляється** → процес вмирає одразу, позиції лишаються відкритими. |
| 14 | Groups | Два рівні: **named pools** (`[pools.<name>]`, кожен зі своїми params і ≥2 accounts; один process = один pool: `trade <pool>`) і **`group_size`** (2–5) всередині strategy/pool — паралельні `DeltaStrategy` задачі в одному process, опційно `regroup_interval` (пересортування за balance). Без `group_size` strategy підтримує **максимум 5** enabled accounts. Кожен enabled account має бути рівно в одному pool. |
| 15 | Багато accounts одночасно | Так, але одиниця торгівлі — **група 2–5 accounts, що хеджують одна одну**. Один account торгувати окремо **не може** (`At least 2 accounts are required`). Account не можна запускати у двох processes одночасно (спільний cookie file, спільні позиції) — захисту від цього в коді немає. |
| 16 | Strategy parameters | Див. §7 — точний список з `TradeConfig`. |
| 17 | Cloudflare | `OmniClient._request`: на 403/429/503 з CF-сторінкою → JSD (`solve_cf_clearance`, локально) або Managed Challenge (`solve_managed_cf_clearance` — зовнішній solver: Astrum якщо `captcha_key`/`CAPTCHA_KEY`, інакше shared gateway `delta-gateway.fly.dev`). Managed Challenge **вимагає proxy**. Після clearance запит повторюється один раз. |
| 18 | Failure modes | Див. §12. |
| 19 | Network/API errors | `AsyncHttp.request`: до 9 спроб на curl/network errors (лінійний backoff 0.75s×n). HTTP-помилки → `ApiError` з тілом відповіді. У циклі будь-який exception → `close_all` → backoff 3m→6m→…→60m; `max_failures=0` = нескінченно. |
| 20 | Retry/reconnect | Так: http retry, `@retry` на `registered`/`get_balances`, re-login на 401, CF re-solve, `close_all` ×3, cycle backoff. Reconnect процесу (restart) — немає, це зона dashboard. |

## 3. Omni data flow

```text
                           per account (own proxy, own cookie jar)
OmniClient ──curl_cffi(chrome, proxy)──► omni.variational.io/api
   │  auth:     /auth/company/{addr} (registered?) · /auth/generate_signing_data · /auth/login → vr-token
   │  account:  /portfolio?compute_margin=true (balance) · /positions · /orders/v2
   │  market:   /metadata/supported_assets (ttl 600s) · /quotes/indicative (price, bid/ask, lot)
   │  trade:    /settlement_pools/(set_)leverage · /orders/new/market · /orders/new/limit
   │            /quotes/accept (reduce-only close) · /orders/cancel
   │  stats:    /points/* · /leaderboard/v2 · /referrals/summary · /transfers · /trades
   │  comp:     /competition/status · /competition/opt_in
   └─ on CF challenge ─► JSD solver (local)  |  Managed ─► Astrum / delta-gateway (gets proxy URL!)

DeltaStrategy.run (per group):
  balances → close_all(leftovers) → loop:
    trade_cycle: balances → pick symbols (market_hours) → plan (find_safe_pair, prime 50% / hedges 50%)
               → load qty / min size / set leverage → entry gate (spread ≤ max_entry_spread_pct)
               → open (limit lead + market hedges | all market) → monitor every trade_heartbeat
                 (missing leg / size drift >5% / leg ROI ≥ position_roi_limit / combined ROI) 
               → close → log Δ and Total P/L
    cooldown  (on error: close_all + backoff)
```

Навантаження на Omni від одного worker під час trade: ~(legs × 2) запитів кожні 15s (`positions` + `quote`).

## 4. Account model

**Engine:** `AccountConfig{name, privkey, proxy, cex_addr, enabled}` — більше полів engine не знає.

**Dashboard (SQLite, новий шар)** — superset, з якого генерується TOML:

| Field | Source |
|---|---|
| `id` (int), `name` (unique, `^[A-Za-z0-9_-]{1,32}$`) | dashboard |
| `enabled` | → `enabled` у TOML |
| `address` (derived from key при збереженні, public) | dashboard |
| `privkey_enc` = `enc:…` (той самий `lib.crypto.encrypt_value`) | → `privkey` у TOML as-is |
| `proxy_enc` (зашифрований тим самим механізмом) | → `proxy` у runtime TOML (див. §9) |
| `group_id` (FK → pool) | → `[pools.*].accounts` / per-worker config |
| `balance`, `positions`, `unrealized_pnl`, `realized_pnl`, `last_sync`, `last_error` | monitor |
| `worker_status` | derived from pool worker |
| `created_at`, `updated_at` | dashboard |

`cex_addr` не показуємо (стосується тільки `move`, який виключено).

## 5. Proxy model

- Engine: один `proxy` string на account, формати `http(s)://user:pass@host:port` або `host:port:user:pass`. SOCKS у коді ніде не згадано — **не додаємо**.
- Dashboard: 1 account = 1 proxy; validation на unique (попередження, якщо той самий proxy на двох accounts).
- `TEST PROXY`: reuse `lib.proxy._check_proxy` (ipify IP + latency) **+** додатковий Omni reachability check через `OmniClient.registered()` (той самий proxy). Результат: `OK / FAILED`, IP, latency, last_check, error (redacted).
- В UI/логах proxy показується тільки як `http://host:port auth` (є готовий `lib.proxy._format_proxy`).

## 6. Trading process model (ключове рішення)

**Факт:** engine торгує групами 2–5 accounts; окремий account не торгує. Тому:

- **Worker = один OS process `apps/omni.py -c runtime/workers/<group>.toml trade`**, що обслуговує **одну групу** (2–5 accounts).
- Кожен worker отримує **власний згенерований config** у legacy-форматі (top-level strategy + лише свої accounts). Це використовує вже перевірений шлях `select_strategy()` без pools і ізолює групи: помилка config однієї групи не блокує інші.
- 20 accounts → напр. 10 workers по 2, або 4 по 5 (вибір топології — питання до тебе, §15).
- **Start/Stop/Restart account** = дія над групою цього account (UI показує, які ще accounts зачепить, і просить confirmation).
- **Stop** = `SIGINT` (один раз) → чекаємо graceful `close_all` (timeout, напр. 180s) → лише потім `SIGKILL` + обов'язкова перевірка позицій.
- **Lock/idempotency:** per-group `asyncio.Lock` у Process Manager + таблиця `workers` (unique `group_id` з активним PID) + file lock `runtime/locks/<group>.lock`. Account може належати тільки одній групі (DB constraint) → дубль worker для account неможливий.
- **Crash:** exit без запиту на stop (навіть з code 0 — engine повертається з 0 після `max_failures`) = `ERROR`. Restart policy: `max_restarts` (default 3), exponential backoff (60s→…), `cooldown` вікно; після ліміту — `ERROR (manual)`. Перед auto-restart — перевірка позицій.
- **Після рестарту VPS/dashboard:** усі workers `STOPPED` (без autostart). Monitor при старті шукає **orphaned positions** на зупинених accounts і показує банер з кнопкою CLOSE. (Engine і так робить `close_all` на старті `trade`, але тільки коли ти натиснеш START.)

## 7. Strategy / config model

Реальні параметри `TradeConfig` (тільки їх показуємо в UI):

| Param | Type / limits (з коду) | Default |
|---|---|---|
| `symbols` | list[str], ≥1; перевіряються через `supported_assets` | — (required) |
| `symbols_per_trade` | int 1–4; якщо >1 — рівно стільки symbols | 1 |
| `leverage` | int 1–49 (`gt=0, lt=50`) | 10 |
| `trade_size_usd` | `{min,max}` float >0 | — |
| `trade_size_pct` | float 0.01–1.0, **XOR** з `trade_size_usd` | — |
| `trade_duration` | `{min,max}` duration (`"15m"`) | required |
| `trade_cooldown` | `{min,max}` duration | required |
| `trade_heartbeat` | duration | 15s |
| `position_roi_limit` | float (0,1) | 0.8 |
| `combined_roi_limit` | float (0,1) | 0.1 |
| `max_failures` | int ≥0, 0 = infinite | 0 |
| `market_hours` | `auto` / `strict` / `off` | auto |
| `use_limit` | bool | false |
| `limit_wait` / `limit_wait_retries` / `limit_market_fallback` | duration / int ≥0 / bool | 90s / 99 / true |
| `max_entry_spread_pct` | Decimal >0 or none | 0.25 |
| `entry_gate_wait` / `entry_gate_poll` | duration / 1–10s | 5m / 3s |
| `first_as_prime` | bool (ігнорується при `group_size`) | false |
| `group_size` / `regroup_interval` | 2–5 / duration | none |
| app-level: `balance_transfer_delay`, `captcha_key`, `[telegram]` | — | — |

Не показуємо: `balance_target*`, `deposit_min_amount` (тільки для `deposit`/`withdraw`).

**Ієрархія:** `Global Strategy` → `Group overrides` → (per-account strategy overrides **не існують** в engine — не вигадуємо).

**Validation:** backend будує той самий pydantic `TradeConfig`/`AppConfig` з engine (import, без копіювання правил) + дзеркалить `runner._check_cfg` (size XOR, ≤5 accounts without `group_size`, divisibility). Помилка = не зберігаємо.

**Apply flow:** validate → save new version (таблиця `config_versions`, попередня лишається = backup) → render TOML → diff (old vs new, secrets masked) → `restart_required` = будь-який worker, чий rendered config змінився, зараз running → explicit confirmation → (опційно) restart зачеплених groups.

## 8. Proposed dashboard architecture

```text
Browser (React SPA)  ──HTTPS──►  Caddy (TLS, headers)  ──►  app container
                                                             ├─ FastAPI backend (uvicorn, 1 process)
                                                             │   ├─ Auth (argon2, session cookie, CSRF, rate limit)
                                                             │   ├─ Account Manager (CRUD, encrypt via lib.crypto)
                                                             │   ├─ Config Manager (versions, render TOML, diff)
                                                             │   ├─ Process Manager (subprocess per group, SIGINT stop,
                                                             │   │     locks, restart policy, log capture → events)
                                                             │   ├─ Monitor (in-process OmniClient: balance, positions,
                                                             │   │     prices; staggered polling; CF-aware backoff)
                                                             │   ├─ Actions (close / close-all with verification)
                                                             │   └─ SSE stream (status, balances, positions, events)
                                                             ├─ workers: `apps/omni.py -c runtime/workers/<g>.toml trade`
                                                             └─ SQLite (volume)
```

Принципи:
- Dashboard **не виконує довільних shell commands**. Process Manager має allowlist: `trade` (subprocess). Close/positions/balances/login/proxy-test викликаються **in-process через імпорт існуючих функцій** (`OmniClient`, `strategy.execution.close_all`, `lib.proxy._check_proxy`) — без змін у них.
- `deposit`, `withdraw`, `move`, `config decrypt` — **не доступні взагалі**.
- **Close account/group:** тільки коли worker групи зупинений (інакше спочатку STOP, бо закриття однієї ноги hedge під час роботи worker дає незахеджену експозицію). Після `close_all` — повторне читання `positions()`; успіх лише якщо 0 позицій і 0 pending orders.
- **CLOSE ALL:** preview (accounts, open positions, balances, strategy) → typed confirmation → stop всіх workers (SIGINT, їх власний cleanup) → `close_all` для кожного account з позиціями → verification → progress по кожному account у SSE.
- **Real-time:** SSE (простіше за WebSocket, односпрямовано). Monitor: balances+positions кожні 60s на account, stagger по всіх accounts; ціни — один quote на symbol за цикл; при CF/429 — backoff per account. Worker status — миттєво з Process Manager; події — з парсингу stderr workers.
- **Supporter check** (`lib/support.py`) лишається недоторканим: кожен worker проходить звичайний `setup_app`, тобто check і banner відпрацьовують як задумав автор. Dashboard його не обходить і не приховує.

## 9. Security model

| Asset | Where | Protection |
|---|---|---|
| Private keys | SQLite `privkey_enc` (`enc:` Fernet/PBKDF2) → runtime TOML ще раз як `enc:` | ніколи не повертаються API (write-only field), не логуються, pydantic `SecretStr` в engine |
| `DF_CONFIG_PASSWORD` (master) | `.env` на VPS (chmod 600) / Docker secret, **не** в image, **не** в backup разом з DB | передається лише в env workers |
| Proxy credentials | SQLite зашифровано; у runtime TOML — plaintext (engine не вміє decrypt proxy) у `runtime/` (0700, tmpfs або volume 0600) | redaction у логах/UI |
| Omni session (`vr-token`, `cf_clearance`) | `.cache/*.pkl` plaintext pickle (engine behavior) | volume з обмеженими правами; не в backup |
| Dashboard password | argon2id hash у DB або env | rate limit, lockout |
| Captcha key | encrypted `captcha_key` у runtime TOML | — |

Додатково: session cookie `HttpOnly; Secure; SameSite=Strict`, CSRF token на всі mutating запити, CSP, backend слухає тільки внутрішню мережу Docker, публічний лише Caddy 443/80. Log redaction filter для всіх рядків від workers: `0x[0-9a-fA-F]{64}`, `enc:…`, `user:pass@`, `vr-token`, `cf_clearance`.

**Знахідки, які треба знати:**
1. **Shared Cloudflare solver отримує повний proxy URL з credentials** (`solve_managed_cf_clearance` шле `proxyURL` у `delta-gateway.fly.dev`, або в Astrum, якщо задано `captcha_key`). Це by design (solver має ходити з того ж IP). Рекомендація: власний Astrum `captcha_key`.
2. Proxy не шифрується engine'ом (див. вище).
3. Telemetry (PostHog, anonymous) і update-check увімкнені за замовчуванням; вимикаються env `DF_TELEMETRY=0`, `DF_NO_UPDATE_NOTIFIER=1`.
4. `ApiError` включає тіло відповіді API в повідомлення → потрапляє в логи (секретів там не очікується, але redaction все одно застосовуємо).

## 10. Database architecture (SQLite, WAL)

```text
users(id, username, password_hash, created_at, last_login_at)
groups(id, name, enabled, strategy_overrides_json, created_at, updated_at)
accounts(id, name UNIQUE, address UNIQUE, enabled, group_id FK NULL, privkey_enc, proxy_enc,
         created_at, updated_at)
account_state(account_id PK, balance, positions_json, unrealized_pnl, realized_pnl,
              last_sync, last_error, proxy_status, proxy_ip, proxy_latency_ms, proxy_checked_at)
workers(id, group_id UNIQUE, status, pid, started_at, stopped_at, exit_code, last_error,
        last_success_at, restart_count, desired_state)
config_versions(id, created_at, author, global_strategy_json, rendered_hash, note)
events(id, ts, account, worker, level, event, message)          -- retention N days
metrics(ts, account_id, balance, unrealized_pnl)                 -- historical, downsampled
```

## 11. Deployment model

- `docker compose up -d` → `caddy` + `app` (backend + built frontend + engine code, Python 3.14 + `uv sync --locked`). Workers — subprocesses в `app` (окремий container на account не потрібен).
- Volumes: `data/` (SQLite), `runtime/` (rendered configs, locks), `cache/` (engine `.cache`), `support/` (`~/.local/share/delta-farmer`), `logs/`.
- `init: true` (tini), `stop_signal: SIGTERM` на backend → backend робить SIGINT усім workers і чекає; `stop_grace_period: 300s`.
- Initial state після deploy/restart — **STOPPED**, autostart вимкнено.
- Env: `DF_CONFIG_PASSWORD`, `DASHBOARD_ADMIN_PASSWORD_HASH`, `SESSION_SECRET`, `DF_LOG_FILE=0` (логи збирає backend), `LOGURU_LEVEL=DEBUG`, `DF_NO_UPDATE_NOTIFIER=1`, опційно `DF_TELEMETRY=0`.
- Ресурси: ~100–150 MB RAM на worker process (curl_cffi, eth_account, pydantic) → 10 workers + backend ≈ 1.5–2 GB. Рекомендовано VPS 2 vCPU / 4 GB. Старт worker-а: PBKDF2 480k iters на кожен key (≈0.2–0.5s на key).

## 12. Risks & failure modes

| Risk | Наслідок | Mitigation |
|---|---|---|
| SIGTERM/SIGKILL worker (docker stop, OOM, reboot) | позиції лишаються відкритими, можливо одна нога | stop тільки через SIGINT; grace period; orphaned-positions detector; engine робить `close_all` при наступному START |
| Два процеси на одному account | подвійні ордери, конфлікт cookie | DB constraint + per-group lock |
| Новий enabled account без групи | engine не завантажить config з pools | per-worker configs; нові accounts за замовчуванням `disabled` / без групи не рендеряться |
| Engine завершується з code 0 після `max_failures` | виглядає як "нормальна" зупинка | exit без stop-запиту = ERROR |
| Ручний CLOSE однієї ноги під час роботи worker | незахеджена експозиція | CLOSE вимагає зупиненого worker |
| Додаткові запити dashboard → CF challenges, витрати solver | повільна робота / гроші | 60s polling, stagger, backoff, кеш цін |
| Managed challenge без proxy | `RuntimeError` | proxy обов'язковий при Add Account |
| Account не registered на Omni (нема settlement pool) | worker падає на старті `Not registered` | Add Account → Test показує `registered()` |
| Omni API зміни | помилки парсингу | engine оновлюється з upstream; dashboard не дублює wire-протокол |
| Liquidation price / available balance / margin | в engine не парситься | показуємо "n/a", поки не підтвердимо поля з реального traffic (без вигадування) |
| Multi-accounting / proxies | може суперечити Terms of Service Omni і правилам points-програми; ризик бану/обнулення points | твоє рішення; dashboard цього не змінює |

## 13. Compatibility constraints

- Python **3.14** (`requires-python ==3.14.*`), залежності з `uv.lock`; backend живе в тому ж venv, імпортує engine.
- Не змінювати: `clients/omni.py`, `strategy/*`, `lib/crypto.py`, `lib/support.py`, `lib/telemetry.py`, `lib/unwaf_*.py`.
- Не видаляти/обходити supporter check (upstream delta-farmer rules) — dashboard його не чіпає.
- Upstream updates: наш код у `dashboard/`, `deploy/`, `docs/` → `git merge upstream/main` без конфліктів.
- `readme.md` is the upstream engine manual. `README.md` is this snapshot's entry point.
- `.gitignore` вже ігнорує `configs/`, `logs/`, `.env`, `*.txt`.

---

## Files to create

| Path | Purpose |
|---|---|
| `dashboard/backend/app/main.py` | FastAPI app, lifespan (start monitor, stop workers gracefully) |
| `dashboard/backend/app/settings.py` | env config (paths, secrets, polling intervals, restart policy) |
| `dashboard/backend/app/db.py`, `models.py`, `migrations/` | SQLite schema (§10) |
| `dashboard/backend/app/auth.py` | login, argon2, sessions, CSRF, rate limit |
| `dashboard/backend/app/secrets.py` | wrapper над `lib.crypto.encrypt_value/decrypt_value` + redaction |
| `dashboard/backend/app/accounts.py` | Account Manager: CRUD, address derivation, test (proxy + Omni login/registered) |
| `dashboard/backend/app/groups.py` | groups (≙ engine group of 2–5), membership rules |
| `dashboard/backend/app/config_manager.py` | strategy validation via engine models, versions, TOML render, diff, restart detection |
| `dashboard/backend/app/process_manager.py` | subprocess lifecycle, SIGINT stop, locks, restart policy, log capture |
| `dashboard/backend/app/log_parser.py` | worker stderr → structured events (opened/closed/errors/CF/login) |
| `dashboard/backend/app/monitor.py` | polling balances/positions/prices, orphan detection, health |
| `dashboard/backend/app/actions.py` | close / close-all with verification + progress |
| `dashboard/backend/app/api/*.py` | REST routes + `/api/stream` (SSE) |
| `dashboard/frontend/` | React + TypeScript + Vite SPA: Overview, Accounts, Positions, Strategy, Activity, Competition, Settings |
| `dashboard/tests/` | pytest (§ testing plan) |
| `deploy/Dockerfile` | multi-stage: frontend build → Python 3.14 + uv |
| `deploy/docker-compose.yml`, `deploy/Caddyfile`, `deploy/.env.example` | runtime |
| `deploy/scripts/backup.sh`, `restore.sh` | backups |
| `dashboard/README.md` | install / operate |
| `docs/security.md`, `operations.md`, `troubleshooting.md`, `deployment.md` | docs |

## Files to modify

| Path | Change | Required? |
|---|---|---|
| `.gitignore` | додати `data/`, `runtime/`, `dashboard/frontend/node_modules`, `dashboard/frontend/dist` | так (тривіально) |
| `pyproject.toml` | окрема dependency-group `dashboard` (fastapi, uvicorn, argon2-cffi, …) + `uv.lock` | так |
| `lib/models.py` | *опційно*: decrypt validator для `proxy` (3 рядки, аналог `privkey`) — щоб proxy не лежав plaintext у runtime TOML | **на твоє рішення** |
| `lib/cli.py` | *опційно*: SIGTERM → той самий graceful шлях, що SIGINT (safety net) | **на твоє рішення** |

Торгова логіка (`clients/omni.py`, `strategy/*`) — **без змін**.

---

## Migration / rollout plan

1. VPS hardening (SSH keys, ufw 22/80/443, fail2ban, unattended-upgrades) → Docker.
2. `docker compose up -d` → усе STOPPED. Import існуючого `configs/omni.toml` (якщо є) → DB (keys уже `enc:`, re-encrypt не потрібен при тому ж паролі).
3. Stage 1: 1 account, read-only (balance/positions/proxy/login).
4. Stage 2: 1 група з 2 accounts (engine не торгує 1 account): start/stop/restart/close, перевірка SIGINT cleanup.
5. Stage 3: та сама група — hedge behavior, verification після close.
6. Stage 4–6: 5 → 10 → 20 accounts (додаємо групи), на кожному етапі чекліст: balances, positions, PnL, proxy mapping, worker status, logs, restart, close, errors.

## Testing plan

- Framework: існуючий `pytest` + `pytest-asyncio`; `ruff`, `ty` для Python; `tsc`, `eslint`, `vite build` для frontend.
- Integration boundaries тестуються реально: справжній SQLite, справжній `lib.crypto`, справжні subprocesses (fake worker script, що імітує SIGINT-cleanup / crash / exit 0), справжній TOML render + `AppConfig`/`TradeConfig` validation з engine, справжній HTTP через FastAPI TestClient з auth/CSRF.
- Omni API мокається тільки на рівні `OmniClient` fake (не заморожуємо wire-протокол).
- Покриття: 18 пунктів з master prompt (CRUD, encryption, proxy validation, auth, start/stop/restart, duplicate prevention, close, close all + verification, start/stop/restart all, crash recovery + restart limits, config validation, **secret leakage scan** API-відповідей/логів/events, authorization на кожному mutating endpoint, groups).
- Локально на цій Windows-машині немає `uv`/Python 3.14/Docker → tests/lint/build запускаються в Docker (`deploy/Dockerfile` test stage) або на VPS.
