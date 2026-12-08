# Security

## Модель загроз (коротко)

| Актив | Де лежить | Захист |
|---|---|---|
| Private keys | SQLite `privkey_enc`, worker TOML | `enc:` Fernet + PBKDF2-SHA256 480k (engine `lib/crypto.py`); write-only в API; redaction |
| Proxy credentials | SQLite `proxy_enc`, worker TOML | те саме шифрування; в UI лише `scheme://host:port auth`; HMAC-відбиток для перевірки унікальності |
| Captcha key (Astrum) | SQLite `settings.captcha_key_enc` | шифрування; у workers передається через env `CAPTCHA_KEY` |
| Master password `DF_CONFIG_PASSWORD` | `deploy/.env` (0600) | не в image, не в git, не в backup; тримати офлайн-копію |
| Omni sessions (`vr-token`, `cf_clearance`) | volume `engine-cache` (pickle, як у engine) | не в backup; volume доступний тільки контейнеру |
| Dashboard password | SQLite `users` (argon2id) | rate limit, sessions server-side |

## Що гарантує код

- **Frontend не отримує секретів.** Жоден endpoint не повертає privkey, proxy URL чи captcha key. Поля вводу `type=password`, значення очищаються після Save. `localStorage` і `sessionStorage` не використовуються; CSRF token живе тільки в пам'яті.
- **Redaction** (`dashboard/vault.py`) застосовується до всіх рядків workers, подій, помилок API і логів backend: 64-hex ключі, `enc:` blob-и, `user:pass@`, `host:port:user:pass`, `vr-token`/`cf_clearance`/`cookie`/`token`/`clientKey`, а також точні розшифровані proxy і captcha key.
- **Authentication:** argon2id, мінімум 12 символів, session cookie `HttpOnly; Secure; SameSite=Strict`. Sessions зберігаються як SHA-256 від token. Rate limit: 5 спроб за 15 хв на IP і на username.
- **CSRF:** кожен POST/PUT/PATCH/DELETE вимагає заголовок `X-CSRF-Token`, прив'язаний до session.
- **Authorization:** усі `/api/*`, крім `/api/health` і `/api/auth/login`, вимагають session. Критичні дії (START/STOP/RESTART/CLOSE ALL, add/delete account, strategy apply) додатково вимагають явного `confirm`.
- **Headers:** CSP `default-src 'self'`, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, HSTS (Caddy), `Cache-Control: no-store` для API.
- **Немає shell:** backend запускає лише одну фіксовану команду (`python -m apps.omni -c <file> trade`) через `exec` без shell. `withdraw`, `move` і `config decrypt` через dashboard недоступні.
- **Deposit** (гаманець → Omni) доступний лише як дія оператора: CSRF + session, обов'язкове введення `DEPOSIT`, один депозит за раз, повторна перевірка балансу гаманця перед кожною відправкою, жодних автоматичних повторів при невідомому стані. Використовується `OmniClient.deposit` engine (валідація permit: chain, контракт USDC, owner, spender = settlement pool, сума, deadline). Доступ до dashboard = можливість внести кошти з гаманців accounts на їхні ж Omni-рахунки.
- **Container:** non-root (uid 10001), `read_only`, `cap_drop: ALL`, `no-new-privileges`. Публічні тільки порти Caddy 80/443.

Тести на все це лежать у `dashboard/tests/test_security.py`: auth, CSRF на кожному mutating endpoint, сканування всіх відповідей API на витік секретів, redaction patterns.

## Відомі ризики (рішення за вами)

1. **Shared Cloudflare solver** (за замовчуванням) отримує повний proxy URL з логіном і паролем, коли Omni показує Managed Challenge. Це закладено в engine (`lib/unwaf_cf.py`). Власний Astrum key у Settings прибирає автора з цього ланцюга, але Astrum proxy бачити буде.
2. **`DF_CONFIG_PASSWORD` у `.env`** видно через `docker inspect` тому, хто має root або доступ до групи docker на VPS. Доступ до VPS = доступ до ключів. Тримайте SSH закритим (див. deployment.md).
3. **Engine пише cookies сесій Omni у pickle без шифрування** (`.cache/`). Це поведінка upstream.
4. **Upstream-баг:** зашифрований `captcha_key` у TOML engine не розшифровує (`OmniConfig.captcha_key` не має decrypt validator). Dashboard обходить це: передає ключ через env `CAPTCHA_KEY`, а не через TOML.
5. **Multi-accounting через proxies** може порушувати Terms of Service Omni і правила points-програми.
