# Operations

## Стани worker

| Стан | Значення |
|---|---|
| `STOPPED` | Процесу немає. Початковий стан після deploy і restart dashboard. |
| `STARTING` → `RUNNING` | Процес engine запущено, торгує групою. |
| `STOPPING` | Надіслано SIGINT. Engine закриває позиції (`close_all`). |
| `RESTARTING` (backoff) | Worker впав з кодом ≠ 0, авто-restart через backoff (60s, 120s, …). |
| `ERROR` | Впав без запиту на stop. Показано exit code, причину, час і останню успішну дію. Після ліміту restart-ів потрібна ручна дія. |
| `ORPHANED` | Процес з попереднього запуску dashboard ще живий. Потрібен STOP. |

Engine завершується з кодом 0 після `max_failures`. Dashboard вважає це `ERROR` і **не** перезапускає worker, бо engine сам вирішив зупинитись.

## Щоденне

- **Overview:** `accounts online`, проблеми конкретних accounts, orphaned positions (позиції без активного worker), помилки, health.
- **Positions:** фільтри account / symbol / side / status. `orphaned` означає, що позиція відкрита, а worker не працює.
- **Activity:** події worker (start/stop/crash/restart), login, proxy, відкриття і закриття, `pnl` (рядки engine `Δ … Total P/L`), помилки API і мережі, Cloudflare, зміни конфігу, CLOSE.
- **Worker log** (Accounts → група → Log): останні 400 рядків, уже після redaction.

## Критичні дії

- **STOP** — SIGINT, чекаємо до `DASH_STOP_TIMEOUT` (300 s). Якщо не встиг, kill і позначка «verify positions».
- **CLOSE / CLOSE ALL** — спочатку STOP відповідних груп (engine закриває свої позиції), потім `close_all` engine для кожного account і **повторне читання** позицій і pending orders з Omni (до 3 спроб). Успіх тільки при 0/0. Під час CLOSE старт цих груп заблоковано.
- **Зміна strategy** — нова версія (попередня лишається як backup) + diff. Running workers продовжують працювати зі старим конфігом, доки не зробите restart (бейдж `restart required`).

## Додати account #21

Accounts → Add Account → Test → додати в групу (зупинену) → START групи. Змін коду не потрібно.
Якщо група вже має 5 accounts і не використовує `group_size`, створіть нову групу. Інакше задайте `group_size` в overrides групи.

## Backup / restore

```bash
deploy/scripts/backup.sh 14                  # щодня з cron; тримає 14 днів
deploy/scripts/restore.sh deploy/backups/dashboard-20260929-030000.db
```

Backup містить лише зашифровані секрети. Для відновлення потрібен той самий `DF_CONFIG_PASSWORD`: тримайте його окремо (password manager / офлайн), **не поруч** із backup.
Скопіюйте `deploy/backups/` з VPS в інше місце (наприклад `rsync` на домашній ПК).

Приклад cron (`crontab -e` під ops):

```
0 3 * * * /opt/omni/deploy/scripts/backup.sh 14 >> /opt/omni/deploy/backups/backup.log 2>&1
```

## Ресурси

Engine: ~100–150 MB RAM на worker. Monitoring: 2 запити на account кожні 60 s плюс profile раз на 30 хв.
При 20 accounts у 10 групах: ≈1.5–2 GB RAM. Overview → Health показує RAM і load average.
