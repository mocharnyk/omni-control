# Troubleshooting

| Симптом | Причина / що робити |
|---|---|
| Dashboard не стартує: `DF_CONFIG_PASSWORD is not set` | Заповніть `deploy/.env`. Без master password секрети не можна ні зберегти, ні розшифрувати. |
| `Invalid password or corrupted data` у worker log | `DF_CONFIG_PASSWORD` не той, яким шифрувались ключі (наприклад після restore). Поверніть правильний пароль. |
| Не можу увійти, 429 | Rate limit (5 спроб / 15 хв). Зачекайте. Скинути пароль: `docker compose run --rm app python -m dashboard create-user admin`. |
| Test: proxy `failed` | Proxy недоступний, неправильні credentials або формат. Формати: `http://user:pass@host:port`, `host:port:user:pass`. |
| Test: `omni_registered` ✗ | Для адреси немає settlement pool на Omni. Зробіть перший депозит вручну через Omni UI. |
| Test: `omni_login` ✗ з `Cloudflare…` | Omni показав challenge. Shared solver може бути перевантажений або без коштів. Додайте свій Astrum key (Settings) і повторіть. |
| START: `потрібно щонайменше 2 enabled accounts` | Engine торгує тільки групою ≥ 2. |
| START: `Single-group mode supports up to 5 enabled accounts` | Без `group_size` у групі може бути максимум 5 accounts. Розділіть групу або задайте `group_size` в overrides. |
| START: `… is not divisible by group_size=…` | Кількість enabled accounts має ділитися на `group_size`. |
| Worker `ERROR`, exit 0 | Engine зупинився сам після `max_failures`. Причину див. у Log / Activity. |
| Worker `ERROR`, `Restart limit reached` | 3 crash за годину. Прочитайте Log, виправте причину, START вручну. |
| `ORPHANED` після restart | Процес з попереднього запуску ще живий. Натисніть STOP (SIGINT), дочекайтесь завершення. |
| Orphaned positions на Overview | Позиції відкриті, а worker не працює (kill, restart VPS). Engine закриє їх сам при наступному START, або зробіть CLOSE. |
| CLOSE: `still open: N positions` | Omni не підтвердив закриття після 3 спроб. Перевірте в Omni UI, повторіть CLOSE, подивіться Activity (API errors). |
| Баланс `—`, `Monitoring failed` | Помилка proxy / Omni / Cloudflare. Monitoring робить backoff (до 10 хв) і сам відновиться. |
| `Symbols not found` у worker log | Символу немає на Omni або він у close-only. Змініть `symbols` у Strategy. |
| Live-оновлення не працює («reconnecting…») | SSE обривається проксі. Для Caddy вже стоїть `flush_interval -1`; інший проксі має не буферизувати `/api/stream`. |
| Після `docker compose up -d` workers зупинились | Так задумано: новий container = усі workers STOPPED, без автостарту. |
| `Cloudflare task creation failed: {'detail': 'Invalid Fly-Client-IP'}` | Shared solver автора (`delta-gateway.fly.dev`) не приймає IPv6-клієнтів, а сервер з IPv6 ходить до нього саме через IPv6. Рішення без зміни engine: `RestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK` у systemd unit (див. `deploy/systemd/vari-dashboard.service`), тоді libcurl переходить на IPv4. Альтернатива: власний Astrum `captcha_key`. |
