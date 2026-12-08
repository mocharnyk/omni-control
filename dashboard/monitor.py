# Read-only monitoring: balances, positions, PnL, proxy and login health.
# Low, staggered polling (default 60s per account) to keep Omni / Cloudflare load small.
import asyncio
import json
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from .events import EventBus
from .omni import OmniGateway
from .settings import Settings
from .store import Store

METRICS_EVERY = 300.0
MAX_BACKOFF = 600.0
SYNC_TIMEOUT = 90.0
SYNC_CONCURRENCY = 4  # one at a time, 67 accounts took ~200 s per sweep (online window 240 s)
CHECK_TIMEOUT = 150.0  # login may include a Cloudflare solve


class Monitor:
    def __init__(self, settings: Settings, store: Store, gateway: OmniGateway, bus: EventBus):
        self.settings = settings
        self.store = store
        self.gateway = gateway
        self.bus = bus
        self.db = store.db
        self.started_at = time.time()
        self.last_sweep_at: float | None = None
        self.last_success_at: float | None = None
        self._task: asyncio.Task | None = None
        self._errors: dict[int, int] = {}
        self._skip_until: dict[int, float] = {}
        self._last_metrics: dict[int, float] = {}
        self._was_open: dict[int, bool] = {}
        # called with the account id when its positions just closed (stats load the history)
        self.on_closed: Callable[[int], None] | None = None
        self._account_locks: dict[int, asyncio.Lock] = {}

    def start(self) -> None:
        if self.settings.monitor_enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="monitor")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _lock(self, account_id: int) -> asyncio.Lock:
        return self._account_locks.setdefault(account_id, asyncio.Lock())

    async def _sync_quiet(self, account_id: int, sem: asyncio.Semaphore) -> None:
        async with sem:
            try:
                await self.sync_account(account_id)
            except Exception:
                pass  # recorded in sync_account

    async def _loop(self) -> None:
        await asyncio.sleep(5)
        sem = asyncio.Semaphore(SYNC_CONCURRENCY)
        while True:
            accounts = [a for a in self.store.list_accounts() if a["enabled"]]
            interval = max(10, self.settings.monitor_interval_sec)
            step = interval / max(1, len(accounts))
            # starts stay staggered by `step`; a few syncs may overlap so slow proxies do not
            # stretch the sweep past the "online" window
            tasks: list[asyncio.Task] = []
            try:
                for acc in accounts:
                    if time.time() >= self._skip_until.get(acc["id"], 0):
                        tasks.append(asyncio.create_task(self._sync_quiet(acc["id"], sem)))
                    await asyncio.sleep(step)
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
            self.last_sweep_at = time.time()
            if not accounts:
                await asyncio.sleep(interval)
            self.bus.prune(self.settings.events_retention_days)

    # MARK: Sync

    async def sync_account(
        self, account_id: int, *, with_profile: bool | None = None
    ) -> dict[str, Any]:
        async with self._lock(account_id):
            acc = self.store.get_account(account_id)
            secrets = self.store.account_secrets(account_id)
            self.bus.add_secret(secrets.proxy)
            try:
                snap = await asyncio.wait_for(self.gateway.snapshot(secrets), timeout=SYNC_TIMEOUT)
            except Exception as e:
                self._record_error(acc, e)
                raise
            now = time.time()
            upnl = snap.unrealized_pnl
            self.db.run(
                "UPDATE account_state SET balance = ?, positions_json = ?, unrealized_pnl = ?, "
                "last_sync = ?, last_error = NULL, last_error_at = NULL WHERE account_id = ?",
                (
                    str(snap.balance),
                    json.dumps([p.as_json() for p in snap.positions]),
                    None if upnl is None else str(upnl),
                    now,
                    account_id,
                ),
            )
            if self._errors.pop(account_id, 0):
                self.bus.emit("log", "Monitoring recovered", account=acc["name"], level="success")
            self._skip_until.pop(account_id, None)
            self.last_success_at = now

            row = self.db.one(
                "SELECT profile_synced_at FROM account_state WHERE account_id = ?", (account_id,)
            )
            due = (
                with_profile
                if with_profile is not None
                else ((row or {}).get("profile_synced_at") or 0)
                < now - self.settings.profile_interval_sec
            )
            if due:
                try:
                    prof = await asyncio.wait_for(
                        self.gateway.profile(secrets), timeout=SYNC_TIMEOUT
                    )
                    self.db.run(
                        "UPDATE account_state SET realized_pnl = ?, volume = ?, points = ?, "
                        # first profile of a new account = its baseline (a previous owner's)
                        "base_realized_pnl = COALESCE(base_realized_pnl, ?), "
                        "base_volume = COALESCE(base_volume, ?), "
                        "base_points = COALESCE(base_points, ?), "
                        "referral_json = COALESCE(?, referral_json), "
                        "registered = 1, profile_synced_at = ? WHERE account_id = ?",
                        (
                            str(prof.realized_pnl),
                            str(prof.volume),
                            str(prof.points),
                            str(prof.realized_pnl),
                            str(prof.volume),
                            str(prof.points),
                            None if prof.referral is None else json.dumps(prof.referral),
                            now,
                            account_id,
                        ),
                    )
                except Exception as e:
                    self._record_error(acc, e, count=False)

            flat = not snap.positions
            # a sample right after every close: the closed-trades cost needs a flat balance of
            # each account between two trades, a 5 min sampler could miss a short cooldown
            just_closed = flat and self._was_open.get(account_id, True)
            if flat and self._was_open.get(account_id) is True and self.on_closed:
                try:
                    self.on_closed(account_id)
                except Exception as e:
                    self._record_error(acc, e, count=False)
            self._was_open[account_id] = not flat
            if just_closed or now - self._last_metrics.get(account_id, 0) >= METRICS_EVERY:
                self._last_metrics[account_id] = now
                self.db.run(
                    "INSERT INTO metrics(ts, account_id, balance, unrealized_pnl, flat) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        now,
                        account_id,
                        str(snap.balance),
                        None if upnl is None else str(upnl),
                        int(flat),
                    ),
                )
            self.bus.notify("accounts")
            return {"balance": str(snap.balance), "positions": len(snap.positions)}

    def _record_error(self, acc: dict[str, Any], exc: Exception, *, count: bool = True) -> None:
        msg = self.bus.clean(f"{type(exc).__name__}: {exc}")[:1000]
        self.db.run(
            "UPDATE account_state SET last_error = ?, last_error_at = ? WHERE account_id = ?",
            (msg, time.time(), acc["id"]),
        )
        if count:
            n = self._errors.get(acc["id"], 0) + 1
            self._errors[acc["id"]] = n
            self._skip_until[acc["id"]] = time.time() + min(MAX_BACKOFF, 60 * 2 ** (n - 1))
            if n == 1:  # first failure in a row only, avoids log spam
                event = (
                    "cloudflare"
                    if "cloudflare" in msg.lower()
                    else (
                        "network_error"
                        if any(k in msg for k in ("Curl", "timed out", "Connection"))
                        else "api_error"
                    )
                )
                self.bus.emit(
                    event, f"Monitoring failed: {msg}", level="warning", account=acc["name"]
                )
        self.bus.notify("accounts")

    # MARK: Tests (explicit operator actions)

    async def test_proxy(self, account_id: int) -> dict[str, Any]:
        acc = self.store.get_account(account_id)
        secrets = self.store.account_secrets(account_id)
        self.bus.add_secret(secrets.proxy)
        res = await self.gateway.test_proxy(secrets.proxy)
        err = self.bus.clean(res.error)[:500] if res.error else None
        self.db.run(
            "UPDATE account_state SET proxy_status = ?, proxy_ip = ?, proxy_latency_ms = ?, "
            "proxy_error = ?, proxy_checked_at = ? WHERE account_id = ?",
            (res.status, res.ip, res.latency_ms, err, time.time(), account_id),
        )
        self.bus.emit(
            "proxy_test",
            f"Proxy {res.status}"
            + (f" ({res.latency_ms} ms)" if res.latency_ms else "")
            + (f": {err}" if err else ""),
            account=acc["name"],
            level="success" if res.status == "ok" else "warning",
        )
        if res.status == "ok" and res.ip:
            shared = [
                a["name"]
                for a in self.store.list_accounts()
                if a["id"] != account_id and a["proxy_ip"] == res.ip and a["proxy_status"] == "ok"
            ]
            if shared:
                self.bus.emit(
                    "proxy_test",
                    f"Proxy exit IP {res.ip} is also used by: {', '.join(shared)}",
                    account=acc["name"],
                    level="warning",
                )
        self.bus.notify("accounts")
        return {
            "account_id": account_id,
            "name": acc["name"],
            "status": res.status,
            "ip": res.ip,
            "latency_ms": res.latency_ms,
            "error": err,
        }

    async def test_all_proxies(self, concurrency: int = 5) -> dict[str, Any]:
        sem = asyncio.Semaphore(concurrency)
        accounts = self.store.list_accounts()

        async def one(acc_id: int) -> dict[str, Any]:
            async with sem:
                return await self.test_proxy(acc_id)

        results = await asyncio.gather(*(one(a["id"]) for a in accounts))
        ok = sum(1 for r in results if r["status"] == "ok")
        return {"total": len(results), "ok": ok, "failed": len(results) - ok, "results": results}

    async def test_account(self, account_id: int) -> dict[str, Any]:
        """Add-account verification: proxy → Omni connectivity/login → registered → balance."""
        acc = self.store.get_account(account_id)
        steps: list[dict[str, Any]] = []
        proxy = await self.test_proxy(account_id)
        steps.append(
            {
                "step": "proxy",
                "ok": proxy["status"] == "ok",
                "detail": proxy["error"] or proxy["ip"],
            }
        )
        if proxy["status"] != "ok":
            return {"ok": False, "steps": steps}
        secrets = self.store.account_secrets(account_id)
        try:
            check = await asyncio.wait_for(
                self.gateway.check_account(secrets), timeout=CHECK_TIMEOUT
            )
        except Exception as e:
            msg = self.bus.clean(f"{type(e).__name__}: {e}")[:500]
            steps.append({"step": "omni_login", "ok": False, "detail": msg})
            self.bus.emit("login_failure", msg, account=acc["name"], level="error")
            self.db.run(
                "UPDATE account_state SET last_error = ?, last_error_at = ? WHERE account_id = ?",
                (msg, time.time(), account_id),
            )
            self.bus.notify("accounts")
            return {"ok": False, "steps": steps}
        self.db.run(
            "UPDATE account_state SET registered = ? WHERE account_id = ?",
            (int(check.registered), account_id),
        )
        steps.append(
            {
                "step": "omni_registered",
                "ok": check.registered,
                "detail": None
                if check.registered
                else "Account не зареєстрований на Omni (немає settlement pool) — зробіть перший депозит вручну",
            }
        )
        if not check.registered:
            self.bus.notify("accounts")
            return {"ok": False, "steps": steps}
        self.bus.emit("login_success", "Omni login OK", account=acc["name"], level="success")
        steps.append(
            {
                "step": "balance",
                "ok": True,
                "detail": f"{check.balance:.2f}" if check.balance is not None else None,
            }
        )
        try:
            await self.sync_account(account_id, with_profile=True)
        except Exception:
            pass
        return {"ok": True, "steps": steps}


def dec(value: Any) -> Decimal | None:
    try:
        return Decimal(value) if value not in (None, "") else None
    except Exception:
        return None
