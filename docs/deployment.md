# Deployment на Linux VPS

Рекомендовано: Ubuntu 24.04 LTS, 2 vCPU / 4 GB RAM (≈100–150 MB на worker process + backend), 20+ GB диска.
Потрібен домен з A-записом на IP VPS (для HTTPS від Let's Encrypt через Caddy).

## 1. Базовий hardening

```bash
# під root, одноразово
adduser ops && usermod -aG sudo ops
mkdir -p /home/ops/.ssh && cp ~/.ssh/authorized_keys /home/ops/.ssh/ && chown -R ops:ops /home/ops/.ssh && chmod 700 /home/ops/.ssh
```

`/etc/ssh/sshd_config`: `PasswordAuthentication no`, `PermitRootLogin no`, `KbdInteractiveAuthentication no` → `systemctl restart ssh`
(перед цим перевірте вхід по ключу в іншому терміналі).

```bash
sudo apt update && sudo apt -y upgrade
sudo apt -y install ufw fail2ban unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades
sudo ufw default deny incoming && sudo ufw default allow outgoing
sudo ufw allow OpenSSH && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp
sudo ufw enable
sudo timedatectl set-timezone UTC
```

**Порти:** 22 (SSH, бажано тільки з вашого IP: `ufw allow from <IP> to any port 22`), 80 (ACME + redirect), 443 (dashboard). Порт 8000 **не** відкривати.

> Docker публікує порти в обхід ufw. У compose публікуються лише 80/443 Caddy, app доступний тільки у внутрішній мережі.

## 2. Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ops   # перелогіньтесь; група docker = root-доступ, не додавайте туди інших
```

## 3. Код і конфіг

```bash
sudo mkdir -p /opt/omni && sudo chown ops:ops /opt/omni
git clone <this repo> /opt/omni && cd /opt/omni
cd deploy
cp .env.example .env && chmod 600 .env
openssl rand -base64 32          # → DF_CONFIG_PASSWORD (запишіть офлайн!)
nano .env                        # DOMAIN, DF_CONFIG_PASSWORD
docker compose build
docker compose run --rm app python -m dashboard hash-password
# вставте hash у DASH_ADMIN_PASSWORD_HASH, замінивши кожен "$" на "$$"
docker compose up -d
docker compose ps && docker compose logs -f app
```

Відкрийте `https://<DOMAIN>` і увійдіть. **Усі workers у стані STOPPED**, автозапуску немає.

Альтернатива без домену: приберіть сервіс `caddy`, додайте в `app` `ports: ["127.0.0.1:8000:8000"]`,
`DASH_COOKIE_SECURE=0`. Тоді заходьте тільки через SSH-тунель: `ssh -L 8000:127.0.0.1:8000 ops@vps` → `http://127.0.0.1:8000`.

## 4. Перенос існуючого `configs/omni.toml` (опційно)

Якщо ключі вже зашифровані `config encrypt` тим самим паролем, що ваш `DF_CONFIG_PASSWORD`, простіше і безпечніше додати accounts через **Add Account**. Private key вводиться один раз і одразу шифрується на сервері.

## 5. Rollout (не вмикати 20 accounts одразу)

| Stage | Що робимо | Перевіряємо |
|---|---|---|
| 1 | 1 account, без групи (read-only) | Test: proxy OK, registered, balance; Overview / Accounts |
| 2 | 2 accounts в одній групі (engine не торгує 1 account) | START → RUNNING, лог; STOP (SIGINT → cleanup); RESTART; CLOSE із перевіркою |
| 3 | Та сама група, кілька повних циклів | hedge: протилежні позиції, PnL, `Δ / Total P/L` в Activity |
| 4 | 5 accounts (наприклад 2 групи) | proxy mapping, паралельна робота |
| 5 | 10 accounts | CPU/RAM (Overview → Health), Cloudflare events |
| 6 | 20 accounts | повний чекліст: balances, positions, PnL, proxy, worker status, logs, restart, close, errors |

## 6. Оновлення

```bash
cd /opt/omni
deploy/scripts/backup.sh
git fetch && git log --oneline HEAD..origin/main     # що прийде
git pull
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up -d        # app перезапуститься: workers отримають SIGINT і закриють позиції
```

Upstream delta-farmer: `git remote add upstream https://github.com/vladkens/delta-farmer && git fetch upstream && git merge upstream/main`.
Потім прогнати тести: `docker build -f deploy/Dockerfile --target test .`.

> ⚠️ Будь-який `up -d` із новим image перезапускає app, а отже і всіх workers (з закриттям позицій). Плануйте оновлення між циклами.

## 7. Log rotation і monitoring

- Docker logs: `json-file`, 20 MB × 5 (app), 10 MB × 3 (caddy), налаштовано в compose.
- Логи workers: `data/logs/<група>.log`, ротація 10 MB × 3 (dashboard).
- Activity в SQLite: `DASH_EVENTS_DAYS` (30).
- Зовнішній uptime-check: `https://<DOMAIN>/api/health` (публічний, повертає лише `{"status":"ok"}`).
- `docker compose ps` показує healthcheck контейнера.

## Варіант без Docker: systemd --user

Dashboard працює під звичайним користувачем. Підставте свій hostname у `deploy/systemd/Caddyfile.subdomain`.

```bash
curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
cd ~/omni-delta-farmer
~/.local/bin/uv sync --locked --no-install-project --no-default-groups --group dashboard
(cd dashboard/web && npm ci && npm run build)
# ~/omni-delta-farmer/.env (chmod 600): DF_CONFIG_PASSWORD, DASH_DATA_DIR, DASH_RUNTIME_DIR, DASH_STATIC_DIR,
#   DASH_COOKIE_SECURE=1, DASH_FORWARDED_ALLOW_IPS=127.0.0.1, DF_TELEMETRY=0
cp deploy/systemd/vari-dashboard.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now vari-dashboard
~/omni-delta-farmer/.venv/bin/python -m dashboard create-user admin   # з EnvironmentFile змінними
```

Потрібно `loginctl enable-linger <user>` (щоб сервіс жив без SSH-сесії).
`KillMode=process`: systemd надсилає SIGTERM лише backend, той зупиняє workers через SIGINT. Workers ніколи не отримують SIGKILL посеред угоди.
Caddy (root): додати `deploy/systemd/Caddyfile.subdomain` у `/etc/caddy/Caddyfile`, потім `caddy validate` і `systemctl reload caddy`.

Оновлення: `git push` → на сервері `uv sync …`, `npm run build`, `systemctl --user restart vari-dashboard` (workers отримають SIGINT і закриють позиції).
