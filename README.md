# Omni Control

Multi-account **Omni (Variational)** farm: delta-neutral hedges, points, a local web UI.

Groups of wallets, strategy profiles, start/stop, deposits, rebalance, cost per point, Telegram. You run it on your machine. Not a hosted service.

Private keys are entered in the UI and stored only as `enc:` blobs in local SQLite. Do not paste a seed phrase.

## Safety

This software can move **real funds**.

- Start with **two** accounts and a **tiny** size. Workers boot **STOPPED**; nothing trades until you press START.
- Encrypt keys with `DF_CONFIG_PASSWORD` in `.env` (`chmod 600`), not in git. Keep an offline copy: without it backups cannot be decrypted.
- Dedicated hot wallet per account. Deposit and **rebalance** (Omni → wallet → CEX) need a typed confirmation; they move money.
- Do not expose the UI to the internet without HTTPS and a strong login. Default bind is loopback.
- Delta-neutral is not risk-free: fees, funding, spread, liquidation, a one-sided hedge, or an exchange outage can lose money.

## Run locally

You need [uv](https://docs.astral.sh/uv/) and Node 20+.

```bash
uv sync --locked --all-groups
cd dashboard/web && npm ci && npm run build && cd ../..
export DF_CONFIG_PASSWORD='a-long-random-password'
export DASH_COOKIE_SECURE=0
uv run python -m dashboard create-user admin
uv run python -m dashboard serve --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Frontend hot reload: `cd dashboard/web && npm run dev` (proxies `/api` to port 8000).

VPS / Docker: [`docs/deployment.md`](docs/deployment.md). Security: [`docs/security.md`](docs/security.md). Day-to-day: [`docs/operations.md`](docs/operations.md). CLI of the trading process: [`readme.md`](readme.md).

## What it does

- Groups of 2–5 Omni accounts; each group is one worker that opens opposite legs.
- Encrypted keys and proxies in SQLite; the API never returns them.
- Monitoring, points and cost stats, referrals, optional Telegram.
- Operator-only deposit and rebalance. `withdraw` / `move` / `config decrypt` are not in the UI.

## License

MIT. Copyright (c) 2026 vladkens, (c) 2026 mocharnyk. Keep the copyright notice and the license text. Started from [vladkens/delta-farmer](https://github.com/vladkens/delta-farmer).
