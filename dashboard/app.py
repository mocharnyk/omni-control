# FastAPI application: REST + SSE for the Omni dashboard.
import asyncio
import os
import random
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from . import strategy as st
from .actions import Actions
from .auth import CSRF_HEADER, SESSION_COOKIE, Auth, AuthError, csrf_ok
from .daily_report import DailyReporter
from .db import Database
from .deposits import Deposits
from .events import EventBus
from .exchanges import EXCHANGES, delete_keys, keys_status, save_keys
from .importer import Importer
from .monitor import Monitor, dec
from .notify import MESSAGE_BREAK, TelegramNotifier
from .omni import EngineOmniGateway, OmniGateway
from .points_report import PointsReporter
from .prices import PRICES_FILE, PriceSampler
from .process_manager import ProcessManager, WorkerError
from .rebalance import parse_addresses, save_addresses
from .rebalance import plan as rebalance_plan
from .rebalance_history import history as rebalance_runs
from .rebalance_run import Rebalancer
from .referrals import CLAIMS_SETTING as REF_CLAIMS
from .referrals import drop as drop_ref
from .referrals import refs_message
from .referrals import take as take_ref
from .regroup import Regrouper, even_sizes
from .settings import Settings
from .skew import skew_report
from .stats import (
    StatsService,
    check_line,
    day_label,
    day_start,
    one_mark_upnl_error,
    worker_deltas,
)
from .store import ACTIVE_WORKER_STATES, Store, StoreError
from .summary import build as build_summary
from .summary import local_direct
from .symbol_costs import COSTS_FILE, write_symbol_costs
from .vault import SecretsUnavailable, master_password, redact
from .withdraw_plan import plan_withdrawal

STARTED_AT = time.time()
SUMMARY_GROUP_MIN_VOLUME = 30_000  # a group's $/10k is shown from this closed volume


@dataclass
class Services:
    settings: Settings
    db: Database
    bus: EventBus
    store: Store
    gateway: OmniGateway
    pm: ProcessManager
    monitor: Monitor
    actions: Actions
    auth: Auth
    stats: StatsService
    deposits: Deposits
    importer: Importer
    regrouper: Regrouper
    notifier: TelegramNotifier
    rebalancer: Rebalancer
    prices: PriceSampler


def build_services(settings: Settings, gateway: OmniGateway | None = None) -> Services:
    settings.ensure_dirs()
    master_password()  # fail fast: secrets cannot be stored without DF_CONFIG_PASSWORD
    db = Database(settings.db_path)
    bus = EventBus(db)
    store = Store(db, settings.workers_dir)
    gateway = gateway or EngineOmniGateway()
    pm = ProcessManager(settings, store, bus)
    monitor = Monitor(settings, store, gateway, bus)
    actions = Actions(store, pm, gateway, monitor, bus)
    auth = Auth(
        db,
        session_ttl=settings.session_ttl_sec,
        max_attempts=settings.login_max_attempts,
        window_sec=settings.login_window_sec,
    )
    auth.ensure_user_from_hash(
        os.getenv("DASH_ADMIN_USER") or "", os.getenv("DASH_ADMIN_PASSWORD_HASH") or ""
    )
    store.current_version()  # seed starting strategy
    if key := store.captcha_key():
        os.environ["CAPTCHA_KEY"] = key  # engine clients read it from env (lib/unwaf_cf.py)
        bus.add_secret(key)
    stats = StatsService(store, gateway, bus, enabled=settings.monitor_enabled)
    monitor.on_closed = stats.request_accounts  # a closed trade reaches the figures in ~1 min
    deposits = Deposits(store, gateway, monitor, bus)
    importer = Importer(store, monitor, bus)
    rebalancer = Rebalancer(store, gateway, bus)
    # "update after the cycle" never restarts the dashboard in the middle of a money move
    pm.money_busy = lambda: (
        "депозити" if deposits.busy else "ребаланс / виведення" if rebalancer.busy else None
    )
    return Services(
        settings,
        db,
        bus,
        store,
        gateway,
        pm,
        monitor,
        actions,
        auth,
        stats,
        deposits,
        importer,
        Regrouper(store, bus),
        TelegramNotifier(db, bus),
        rebalancer,
        PriceSampler(store, gateway, bus, settings.runtime_dir / PRICES_FILE),
    )


def _configure_logging(bus: EventBus) -> None:
    """Backend logs (incl. engine client logs from monitoring) are redacted before printing."""
    logger.remove()
    level = os.getenv("LOGURU_LEVEL") or "INFO"

    def sink(message: Any) -> None:
        sys.stderr.write(bus.clean(str(message)))

    logger.add(
        sink,
        level=level,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <7} | {extra[account]} › {message}\n",
        colorize=False,
    )
    logger.configure(extra={"account": "-"})


# MARK: Request models


class PrefarmActualIn(BaseModel):
    # real pre-farm cost incl. other venues (the other hedge leg was on Pacifica); None clears it
    cost: float | None = Field(default=None, ge=-1e6, le=1e6)
    note: str = Field(default="", max_length=300)


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class AccountIn(BaseModel):
    name: str
    privkey: str = Field(repr=False)
    proxy: str = Field(repr=False)
    enabled: bool = False
    group_id: int | None = None


class AccountPatch(BaseModel):
    name: str | None = None
    privkey: str | None = Field(None, repr=False)
    proxy: str | None = Field(None, repr=False)
    enabled: bool | None = None


class ConfirmName(BaseModel):
    confirm: str


class GroupIn(BaseModel):
    name: str


class GroupPatch(BaseModel):
    name: str | None = None
    enabled: bool | None = None


class SectionIn(BaseModel):
    group_ids: list[int]
    section: Literal["main", "test"]


class MembersIn(BaseModel):
    account_ids: list[int]


class VarTermsIn(BaseModel):
    done: bool


VAR_TERMS = "var_terms"  # {account id: {"at", "by"}}: VAR airdrop T&C signed (ticked by hand)


class GroupsSelect(BaseModel):
    group_ids: list[int] = []
    all: bool = False
    confirm: bool = False
    interval_sec: int = Field(0, ge=0, le=3600)


class WithdrawSumIn(BaseModel):
    amount: float = Field(gt=0, le=50000)
    floor: float = Field(200, ge=0)
    min_move: float = Field(15, ge=1)
    regroup: bool = False  # re-form all main groups by balance right after the withdrawal
    max_size: int = 5
    interval_sec: int = Field(120, ge=0, le=3600)
    now: bool = False  # STOP the groups now (positions closed) instead of after their trade
    stop_gap_sec: int = Field(60, ge=0, le=600)  # "now": pause between the group stops
    confirm: str = ""


class RegroupAfterIn(BaseModel):
    group_ids: list[int] = []  # empty = all main groups
    max_size: int = 5
    method: str = "balance"
    prefix: str = "g"
    profile: str | None = None
    interval_sec: int = Field(120, ge=0, le=3600)


class UpdateIn(BaseModel):
    group_ids: list[int] = []
    all: bool = False
    mode: Literal["restart", "update", "stop"] = "restart"
    interval_sec: int = Field(0, ge=0, le=3600)


class AddressesIn(BaseModel):
    text: str = Field(..., max_length=100_000)
    confirm: bool = False


class ExchangeKeysIn(BaseModel):
    api_key: str = Field(..., max_length=500)
    secret: str = Field(..., max_length=500)
    passphrase: str = Field("", max_length=500)


class TopUpIn(BaseModel):
    account_id: int
    amount: float = Field(gt=0)


class RebalanceRunIn(BaseModel):
    stage: Literal["collect", "distribute", "withdraw_all", "transfer", "gas"]
    mode: Literal["avg", "min"] = "avg"
    minimum: float | None = None
    threshold: float = 15
    # withdraw_all: only these accounts (empty = every account with an address), at most this much
    account_ids: list[int] = []
    max_amount: float | None = Field(None, gt=0)
    jitter: float = Field(0, ge=0, le=20)  # distribute: each top-up +-this many $ off the target
    # transfer: exchange -> exchange; address must be a deposit address the destination reports
    src: str = ""
    dst: str = ""
    address: str = ""
    network: Literal["arbitrum", "bsc"] = "arbitrum"
    amount: float | None = Field(None, gt=0)  # None = everything minus the fee
    topups: list[TopUpIn] = []  # distribute: own amount per account (manual top-ups)
    pause_min: float | None = Field(None, gt=0, le=120)  # topups: pause between accounts
    group_id: int | None = None  # collect / distribute: level only this group (its own average)
    eth: float | None = Field(None, gt=0)  # gas: ETH per wallet (raised to the exchange minimum)
    source: str = ""  # distribute: pay only from this exchange ("" = the cheapest)
    confirm: str = ""


class CloseIn(BaseModel):
    account_ids: list[int] = []
    all: bool = False
    confirm: str = ""


class StrategyIn(BaseModel):
    profiles: dict[str, dict[str, Any]]
    default: str
    groups: dict[str, str] = {}


class StrategyApply(StrategyIn):
    base_version: int
    note: str | None = None
    confirm: bool = False
    restart: bool = False


class RegroupIn(BaseModel):
    max_size: int = 5
    method: str = "balance"
    prefix: str = "g"
    profile: str | None = None
    seed: int | None = None
    group_ids: list[int] = []  # empty = all groups
    confirm: bool = False


class ImportIn(BaseModel):
    text: str = Field(repr=False, max_length=200_000)
    prefix: str = "omni"
    enabled: bool = True
    group_size: int | None = None
    group_prefix: str = "g"


class DepositIn(BaseModel):
    account_ids: list[int]
    mode: str = "target"
    value: str
    confirm: str = ""


class TelegramIn(BaseModel):
    token: str | None = Field(None, repr=False)
    chat_id: str = ""
    categories: list[str] = []
    summary_hours: int = 0
    enabled: bool = True
    remove: bool = False


class CaptchaIn(BaseModel):
    value: str = Field("", repr=False)


class PasswordIn(BaseModel):
    current: str = Field(repr=False)
    new: str = Field(repr=False)


class CompetitionJoin(BaseModel):
    account_ids: list[int]
    confirm: bool = False


# MARK: App


def create_app(settings: Settings | None = None, gateway: OmniGateway | None = None) -> FastAPI:
    settings = settings or Settings()
    svc = build_services(settings, gateway)

    def _refuse_during_update() -> None:
        if svc.pm.update_plan or svc.pm.exit_code:
            raise StoreError(
                "Йде «Оновлення коду»: дашборд скоро перезапуститься. Дочекайтеся або скасуйте його.",
                status=409,
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        _configure_logging(svc.bus)
        svc.pm.recover()
        svc.monitor.start()
        svc.stats.start()
        if svc.settings.monitor_enabled:
            svc.prices.start()  # trend skew: the workers' price history
            daily.start()
        svc.notifier.start()
        adopted = [w.name for w in svc.pm._procs.values()]
        svc.bus.emit(
            "log",
            "Dashboard started; "
            + (f"kept running: {', '.join(adopted)}" if adopted else "all workers STOPPED")
            + " (no autostart)",
        )
        # the one exception: groups an operator's "update after the cycle" asked to start again
        svc.pm.resume_after_update()
        svc.pm.resume_queues()  # start / stop queues a restart interrupted
        try:
            yield
        finally:
            await svc.pm.shutdown()  # keep_workers: they keep trading; else graceful SIGINT
            await svc.monitor.stop()
            await svc.stats.stop()
            await svc.prices.stop()
            await daily.stop()
            await svc.notifier.stop()
            await svc.gateway.aclose()

    app = FastAPI(
        title="Omni Dashboard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.svc = svc

    # MARK: Middleware / errors

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(StoreError)
    async def store_error(_req: Request, exc: StoreError):
        return JSONResponse(
            {"detail": svc.bus.clean(str(exc)), "field": exc.field}, status_code=exc.status
        )

    @app.exception_handler(AuthError)
    async def auth_error(_req: Request, exc: AuthError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(SecretsUnavailable)
    async def secrets_error(_req: Request, _exc: SecretsUnavailable):
        return JSONResponse(
            {"detail": "DF_CONFIG_PASSWORD не налаштований на сервері"}, status_code=500
        )

    @app.exception_handler(Exception)
    async def unhandled(_req: Request, exc: Exception):
        logger.error(redact(f"Unhandled {type(exc).__name__}: {exc}"))
        return JSONResponse({"detail": "Internal error"}, status_code=500)

    # MARK: Auth deps

    def current_session(request: Request) -> dict:
        session = svc.auth.session(request.cookies.get(SESSION_COOKIE))
        if not session:
            raise HTTPException(401, "Not authenticated")
        return session

    def mutating(request: Request, session: Annotated[dict, Depends(current_session)]) -> dict:
        if not csrf_ok(session, request.headers.get(CSRF_HEADER)):
            raise HTTPException(403, "CSRF token missing or invalid")
        return session

    User = Annotated[dict, Depends(current_session)]
    Mut = Annotated[dict, Depends(mutating)]

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    @app.post("/api/auth/login")
    async def login(body: LoginIn, request: Request, response: Response):
        token, csrf, username = svc.auth.login(body.username, body.password, client_ip(request))
        response.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            secure=svc.settings.cookie_secure,
            samesite="strict",
            max_age=svc.settings.session_ttl_sec,
            path="/",
        )
        svc.bus.emit("auth", f"Login: {username} from {client_ip(request)}")
        return {"username": username, "csrf": csrf}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response, _s: Mut):
        svc.auth.logout(request.cookies.get(SESSION_COOKIE))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(s: User):
        return {"username": s["username"], "csrf": s["csrf_token"]}

    @app.post("/api/auth/password")
    async def change_password(body: PasswordIn, response: Response, s: Mut):
        svc.auth.change_password(s["user_id"], body.current, body.new)
        response.delete_cookie(SESSION_COOKIE, path="/")
        svc.bus.emit("auth", f"Password changed for {s['username']}", level="warning")
        return {"ok": True}

    # MARK: Health

    @app.get("/api/health")
    async def health():
        return {"status": "ok" if svc.db.healthy() else "degraded"}

    # Unauthenticated status for a local process on the same host (loopback, no proxy
    # headers). Requests that arrived through a reverse proxy get 404.
    def local_only(request: Request) -> None:
        if not local_direct(request.client.host if request.client else None, request.headers):
            raise HTTPException(404, "Not Found")

    @app.get("/healthz", dependencies=[Depends(local_only)])
    async def healthz():
        return {"ok": svc.db.healthy()}

    @app.get("/api/summary", dependencies=[Depends(local_only)])
    async def summary():
        return build_summary(
            svc.stats.week_rows() if svc.stats.updated_at else [],
            svc.store.list_accounts(),
            svc.store.list_groups(),
            ACTIVE_WORKER_STATES,
            svc.stats.updated_at,
            svc.db.healthy(),
        )

    def _system() -> dict[str, Any]:
        accounts = svc.store.list_accounts()
        groups = svc.store.list_groups()
        info: dict[str, Any] = {
            "uptime_sec": time.time() - STARTED_AT,
            "db_ok": svc.db.healthy(),
            "monitor_enabled": svc.settings.monitor_enabled,
            "monitor_interval_sec": svc.settings.monitor_interval_sec,
            "monitor_last_sweep": svc.monitor.last_sweep_at,
            "omni_last_success": svc.monitor.last_success_at,
            "proxies_ok": sum(1 for a in accounts if a["proxy_status"] == "ok"),
            "proxies_failed": sum(1 for a in accounts if a["proxy_status"] == "failed"),
            "proxies_unchecked": sum(1 for a in accounts if not a["proxy_status"]),
            "workers_running": sum(1 for g in groups if g["status"] == "running"),
            "workers_error": sum(1 for g in groups if g["status"] in ("error", "orphaned")),
            "workers_total": len(groups),
            "captcha_key_set": svc.db.get_setting("captcha_key_enc") is not None,
        }
        if hasattr(os, "getloadavg"):
            info["loadavg"] = os.getloadavg()
        try:
            mem = dict(
                line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines()
            )
            info["mem_total_mb"] = int(mem["MemTotal"].split()[0]) // 1024
            info["mem_available_mb"] = int(mem["MemAvailable"].split()[0]) // 1024
        except (OSError, KeyError, ValueError):
            pass
        return info

    @app.get("/api/system")
    async def system(_s: User):
        return _system()

    # MARK: Overview

    @app.get("/api/overview")
    async def overview(_s: User):
        accounts = svc.store.list_accounts()
        groups = svc.store.list_groups()
        active = {g["id"] for g in groups if g["status"] in ACTIVE_WORKER_STATES}
        stale_after = svc.settings.monitor_interval_sec * 3 + 60

        def online(a: dict[str, Any]) -> bool:
            return bool(
                a["last_sync"]
                and time.time() - a["last_sync"] < stale_after
                and not a["last_error"]
            )

        balances = [dec(a["balance"]) for a in accounts if a["balance"] is not None]
        upnl = [dec(a["unrealized_pnl"]) for a in accounts if a["unrealized_pnl"] is not None]
        rpnl = [dec(a["realized_pnl"]) for a in accounts if a["realized_pnl"] is not None]
        orphans = [
            {"id": a["id"], "name": a["name"], "positions": len(a["positions"])}
            for a in accounts
            if a["positions"] and a["group_id"] not in active
        ]
        problems = [
            {
                "id": a["id"],
                "name": a["name"],
                "problem": a["last_error"]
                or (f"proxy {a['proxy_status']}" if a["proxy_status"] == "failed" else None)
                or ("worker error" if a["worker_status"] in ("error", "orphaned") else None)
                or (
                    f"proxy IP shared with {', '.join(a['proxy_ip_shared_with'])}"
                    if a["proxy_ip_shared_with"]
                    else None
                )
                or ("not registered on Omni" if a["registered"] is False else None),
            }
            for a in accounts
        ]
        return {
            "accounts_total": len(accounts),
            "accounts_enabled": sum(1 for a in accounts if a["enabled"]),
            "accounts_online": sum(1 for a in accounts if online(a)),
            "accounts_error": sum(1 for p in problems if p["problem"]),
            "total_balance": str(sum((b for b in balances if b is not None), Decimal(0))),
            "balances_reported": len(balances),
            "unrealized_pnl": str(sum((x for x in upnl if x is not None), Decimal(0))),
            "realized_pnl": str(sum((x for x in rpnl if x is not None), Decimal(0)))
            if rpnl
            else None,
            "open_positions": sum(len(a["positions"]) for a in accounts),
            "workers_active": len(active),
            "workers_total": len(groups),
            "orphans": orphans,
            "problems": [p for p in problems if p["problem"]],
            "latest_errors": svc.db.all(
                "SELECT * FROM events WHERE level IN ('error', 'warning') ORDER BY id DESC LIMIT 10"
            ),
            "latest_activity": svc.db.all("SELECT * FROM events ORDER BY id DESC LIMIT 15"),
            "system": _system(),
        }

    # MARK: Accounts

    @app.get("/api/accounts")
    async def list_accounts(_s: User):
        return svc.store.list_accounts()

    @app.post("/api/accounts")
    async def create_account(body: AccountIn, s: Mut):
        account_id = svc.store.create_account(
            name=body.name,
            privkey=body.privkey,
            proxy=body.proxy,
            enabled=body.enabled,
            group_id=body.group_id,
        )
        svc.bus.emit("account_changed", f"Account added by {s['username']}", account=body.name)
        svc.bus.notify("accounts")
        test = await svc.monitor.test_account(account_id)
        return {"account": svc.store.get_account(account_id), "test": test}

    @app.post("/api/accounts/import/check")
    async def import_check(body: ImportIn, _s: Mut):
        return svc.importer.check(body.text, body.prefix)

    @app.post("/api/accounts/import")
    async def import_run(body: ImportIn, s: Mut):
        job = await svc.importer.run(
            body.text,
            body.prefix,
            enabled=body.enabled,
            group_size=body.group_size,
            group_prefix=body.group_prefix,
            author=s["username"],
        )
        return job.as_json()

    @app.patch("/api/accounts/{account_id}")
    async def update_account(account_id: int, body: AccountPatch, s: Mut):
        svc.store.update_account(
            account_id, name=body.name, privkey=body.privkey, proxy=body.proxy, enabled=body.enabled
        )
        svc.gateway.forget(account_id)
        changed = [k for k, v in body.model_dump().items() if v is not None]
        acc = svc.store.get_account(account_id)
        svc.bus.emit(
            "account_changed",
            f"Account updated by {s['username']}: {', '.join(changed)}",
            account=acc["name"],
        )
        svc.bus.notify("accounts")
        return acc

    @app.delete("/api/accounts/{account_id}")
    async def delete_account(account_id: int, body: ConfirmName, s: Mut):
        acc = svc.store.get_account(account_id)
        if body.confirm != acc["name"]:
            raise StoreError("Для підтвердження введіть точну назву account")
        if acc["positions"]:
            raise StoreError("На account є відкриті позиції — спочатку CLOSE", status=409)
        svc.store.delete_account(account_id)
        svc.gateway.forget(account_id)
        svc.bus.emit(
            "account_changed",
            f"Account deleted by {s['username']}",
            account=acc["name"],
            level="warning",
        )
        svc.bus.notify("accounts")
        return {"ok": True}

    @app.post("/api/accounts/{account_id}/test")
    async def test_account(account_id: int, _s: Mut):
        return await svc.monitor.test_account(account_id)

    @app.post("/api/accounts/{account_id}/sync")
    async def sync_account(account_id: int, _s: Mut):
        try:
            return await svc.monitor.sync_account(account_id, with_profile=True)
        except StoreError:
            raise
        except Exception as e:
            raise StoreError(f"Sync failed: {svc.bus.clean(str(e))[:300]}", status=502) from None

    @app.post("/api/proxies/test-all")
    async def test_all_proxies(_s: Mut):
        return await svc.monitor.test_all_proxies()

    # MARK: Groups

    @app.get("/api/groups")
    async def list_groups(_s: User):
        groups = svc.store.list_groups()
        for g in groups:
            g["queued_at"] = svc.pm.queued.get(g["id"]) or svc.pm.restart_at.get(g["id"])
            g["stop_queued_at"] = svc.pm.stop_queued.get(g["id"])
            g["draining"] = (svc.pm.draining.get(g["id"]) or {}).get("mode")
        return groups

    @app.post("/api/groups")
    async def create_group(body: GroupIn, s: Mut):
        gid = svc.store.create_group(body.name)
        svc.bus.emit("config_changed", f"Group {body.name} created by {s['username']}")
        svc.bus.notify("groups")
        return svc.store.get_group(gid)

    @app.post("/api/groups/section")
    async def groups_section(body: SectionIn, s: Mut):
        names = svc.store.set_group_section(body.group_ids, body.section)
        where = "strategy tests" if body.section == "test" else "main groups"
        svc.bus.emit("config_changed", f"{', '.join(names)} moved to {where} by {s['username']}")
        svc.bus.notify("groups")
        return {"moved": names}

    @app.post("/api/groups/test-reset")
    async def groups_test_reset(body: GroupsSelect, s: Mut):
        names = svc.store.reset_test(body.group_ids)
        svc.bus.emit(
            "config_changed",
            f"Strategy test restarted for {', '.join(names)} by {s['username']}: "
            "its stats so far count as main",
        )
        svc.bus.notify("groups")
        svc.bus.notify("stats")
        return {"reset": names}

    @app.post("/api/groups/regroup/preview")
    async def regroup_preview(body: RegroupIn, _s: User):
        return svc.regrouper.plan(
            max_size=body.max_size,
            method=body.method,
            prefix=body.prefix,
            profile=body.profile,
            seed=body.seed,
            group_ids=body.group_ids or None,
        )

    @app.post("/api/groups/regroup")
    async def regroup(body: RegroupIn, s: Mut):
        if not body.confirm or body.seed is None:
            raise StoreError("Перегрупування потребує підтвердження плану")
        return svc.regrouper.apply(
            max_size=body.max_size,
            method=body.method,
            prefix=body.prefix,
            profile=body.profile,
            seed=body.seed,
            author=s["username"],
            group_ids=body.group_ids or None,
        )

    @app.patch("/api/groups/{group_id}")
    async def update_group(group_id: int, body: GroupPatch, s: Mut):
        svc.store.update_group(group_id, name=body.name, enabled=body.enabled)
        g = svc.store.get_group(group_id)
        svc.bus.emit("config_changed", f"Group {g['name']} updated by {s['username']}")
        svc.bus.notify("groups")
        return g

    @app.put("/api/groups/{group_id}/members")
    async def set_members(group_id: int, body: MembersIn, s: Mut):
        svc.store.set_members(group_id, body.account_ids)
        g = svc.store.get_group(group_id)
        svc.bus.emit(
            "config_changed",
            f"Group {g['name']} members: {', '.join(a['name'] for a in g['accounts'])} ({s['username']})",
        )
        svc.bus.notify("groups")
        svc.bus.notify("accounts")
        return g

    @app.delete("/api/groups/{group_id}")
    async def delete_group(group_id: int, body: ConfirmName, s: Mut):
        g = svc.store.get_group(group_id)
        if body.confirm != g["name"]:
            raise StoreError("Для підтвердження введіть точну назву групи")
        svc.store.delete_group(group_id)
        svc.bus.emit(
            "config_changed", f"Group {g['name']} deleted by {s['username']}", level="warning"
        )
        svc.bus.notify("groups")
        return {"ok": True}

    # MARK: Workers

    def _select_groups(body: GroupsSelect) -> list[int]:
        groups = svc.store.list_groups()
        if body.all:
            return [
                g["id"]
                for g in groups
                if g["enabled"] and len([a for a in g["accounts"] if a["enabled"]]) >= 2
            ]
        known = {g["id"] for g in groups}
        missing = [g for g in body.group_ids if g not in known]
        if missing:
            raise StoreError(f"Невідомі групи: {missing}", status=404)
        return list(dict.fromkeys(body.group_ids))

    def _start_summary(group_ids: list[int]) -> dict[str, Any]:
        accounts = {a["id"]: a for a in svc.store.list_accounts()}
        out = []
        for gid in group_ids:
            plan = svc.store.group_plan(gid)
            eff = plan["effective"]
            out.append(
                {
                    "id": gid,
                    "name": plan["group"]["name"],
                    "status": plan["group"]["status"],
                    "issues": [i.as_dict() for i in plan["issues"]],
                    "accounts": [
                        {
                            "name": m["name"],
                            "balance": accounts[m["id"]]["balance"],
                            "proxy": accounts[m["id"]]["proxy_display"],
                            "proxy_status": accounts[m["id"]]["proxy_status"],
                            "registered": accounts[m["id"]]["registered"],
                        }
                        for m in plan["members"]
                    ],
                    "strategy": eff,
                    "profile": plan["profile"],
                }
            )
        return {
            "groups": out,
            "worker_count": len(out),
            "strategy_version": svc.store.current_version()["id"],
            "defaults": st.defaults(),
            "captcha_key_set": svc.db.get_setting("captcha_key_enc") is not None,
            "valid": all(not g["issues"] for g in out),
        }

    @app.post("/api/workers/preview")
    async def workers_preview(body: GroupsSelect, _s: User):
        return _start_summary(_select_groups(body))

    @app.post("/api/workers/start")
    async def workers_start(body: GroupsSelect, s: Mut):
        if not body.confirm:
            raise StoreError("START потребує підтвердження (confirm)")
        ids = _select_groups(body)
        svc.bus.emit(
            "worker_started", f"START requested by {s['username']} for {len(ids)} group(s)"
        )
        if body.interval_sec >= 60 and len(ids) > 1:
            return svc.pm.queue_start(ids, body.interval_sec)
        return await svc.pm.start_many(ids)

    @app.get("/api/workers/update")
    async def update_status(_s: User):
        return svc.pm.update_status()

    def _regroup_now(params: dict[str, Any], scope: list[int] | None) -> list[int]:
        """Regroup after the cycle, once every group of the scope finished its trade: the plan
        is made now (current balances), a fresh seed for "random"; returns the new group ids."""
        plan = svc.regrouper.apply(
            max_size=int(params["max_size"]),
            method=str(params["method"]),
            prefix=str(params["prefix"]),
            profile=params.get("profile"),
            seed=random.randrange(1, 2**31),
            author=str(params.get("author") or "regroup after the cycle"),
            group_ids=scope,
        )
        names = {g["name"] for g in plan["groups"]}
        return [g["id"] for g in svc.store.list_groups() if g["name"] in names]

    svc.pm.regroup_hook = _regroup_now

    def _withdraw_inputs(only_groups: set[int] | None = None) -> list[dict[str, Any]]:
        """Main-group accounts with balance and exchange address; outside `only_groups` an
        account gets no address, so the plan never takes from it (its group keeps trading)."""
        groups = {g["id"]: g for g in svc.store.list_groups()}
        addr = {r["id"]: r["cex_addr"] for r in svc.db.all("SELECT id, cex_addr FROM accounts")}
        out = []
        for a in svc.store.list_accounts():
            g = groups.get(a["group_id"])
            if not g or g.get("section") == "test" or not a["enabled"]:
                continue
            allowed = only_groups is None or g["id"] in only_groups
            out.append(
                {
                    "id": a["id"],
                    "name": a["name"],
                    "group": g["name"],
                    "group_id": g["id"],
                    "balance": a["balance"],
                    "address": addr.get(a["id"]) if allowed else None,
                }
            )
        return out

    def _withdraw_plan(body: dict[str, Any], only_groups: set[int] | None = None) -> dict[str, Any]:
        accs = _withdraw_inputs(only_groups)
        sizes = even_sizes(len(accs), int(body.get("max_size", 5))) if accs else []
        plan = plan_withdrawal(
            accs,
            Decimal(str(body["amount"])),
            floor=Decimal(str(body.get("floor", 200))),
            min_move=Decimal(str(body.get("min_move", 15))),
            regroup=bool(body.get("regroup")),
            group_sizes=sizes,
        )
        gid = {a["group"]: a["group_id"] for a in accs}
        plan["group_ids"] = sorted({gid[g] for g in plan["groups"] if g in gid})
        return plan

    async def _withdraw_now(params: dict[str, Any], group_ids: list[int]) -> list[int]:
        """Withdraw after the cycle, once the groups finished: the plan again on the balances of
        now (only from these groups), the moves, then (option) the regroup by balance."""
        plan = _withdraw_plan(params, None if params.get("regroup") else set(group_ids))
        amounts = {i["account_id"]: Decimal(i["take"]) for i in plan["items"]}
        job = await svc.rebalancer.start_withdraw(amounts, author=str(params.get("author")))
        while job.status in ("running", "queued"):
            await asyncio.sleep(2)
        if job.status != "done":
            raise StoreError(f"виведення завершилось зі статусом {job.status}")
        if not params.get("regroup"):
            return group_ids
        return _regroup_now(
            {
                "max_size": params.get("max_size", 5),
                "method": "balance",
                "prefix": "g",
                "profile": None,
                "author": params.get("author"),
            },
            None,
        )

    svc.pm.withdraw_hook = _withdraw_now

    @app.post("/api/rebalance/withdraw-sum/preview")
    async def withdraw_sum_preview(body: WithdrawSumIn, _s: User):
        return _withdraw_plan(body.model_dump())

    @app.post("/api/rebalance/withdraw-sum")
    async def withdraw_sum(body: WithdrawSumIn, s: Mut):
        _refuse_during_update()
        if body.confirm != "WITHDRAW":
            raise StoreError("Для підтвердження введіть WITHDRAW")
        plan = _withdraw_plan(body.model_dump())
        if not plan["items"]:
            raise StoreError("Нічого виводити з такими параметрами")
        if body.regroup:  # every main group stops: they are all re-formed afterwards
            ids = [g["id"] for g in svc.store.list_groups() if g.get("section") != "test"]
        else:
            ids = plan["group_ids"]
        params = {
            **body.model_dump(exclude={"confirm", "now", "stop_gap_sec"}),
            "author": s["username"],
        }
        if body.now:
            svc.bus.emit(
                "update",
                f"WITHDRAW NOW requested by {s['username']}: ${plan['total']} from "
                f"{len(plan['items'])} account(s), {len(ids)} group(s) STOP now"
                + (", then regroup by balance" if body.regroup else ""),
                level="warning",
            )
            return {
                "plan": plan,
                "groups": svc.pm.withdraw_now(ids, body.interval_sec, params, body.stop_gap_sec),
            }
        svc.bus.emit(
            "update",
            f"WITHDRAW AFTER CYCLE requested by {s['username']}: ${plan['total']} from "
            f"{len(plan['items'])} account(s), {len(ids)} group(s) stop after their trade"
            + (", then regroup by balance" if body.regroup else ""),
            level="warning",
        )
        return {
            "plan": plan,
            "groups": svc.pm.drain(ids, "withdraw", body.interval_sec, regroup=params),
        }

    @app.post("/api/workers/regroup-after-cycle")
    async def regroup_after_cycle(body: RegroupAfterIn, s: Mut):
        _refuse_during_update()
        scope = body.group_ids or None
        # the parameters are checked now (blockers aside: the groups are still trading)
        svc.regrouper.plan(
            max_size=body.max_size,
            method=body.method,
            prefix=body.prefix,
            profile=body.profile,
            seed=1,
            group_ids=scope,
        )
        groups = svc.store.list_groups()
        ids = scope or [g["id"] for g in groups if g.get("section") != "test"]
        svc.bus.emit(
            "update",
            f"REGROUP AFTER CYCLE requested by {s['username']} for {len(ids)} group(s) "
            f"({'by balance' if body.method == 'balance' else 'random'}, max {body.max_size})",
        )
        params = {
            "max_size": body.max_size,
            "method": body.method,
            "prefix": body.prefix,
            "profile": body.profile,
            "author": s["username"],
            "scope": scope,
        }
        return svc.pm.drain(ids, "regroup", body.interval_sec, regroup=params)

    @app.post("/api/workers/update")
    async def update_after_cycle(body: UpdateIn, s: Mut):
        ids = [g["id"] for g in svc.store.list_groups()] if body.all else body.group_ids
        if not ids:
            raise StoreError("Оберіть групи")
        if body.mode == "stop":
            svc.bus.emit(
                "worker_stopped",
                f"STOP AFTER CYCLE requested by {s['username']} for {len(ids)} group(s)",
            )
            return svc.pm.drain(ids, "stop")
        what = "update the dashboard" if body.mode == "update" else "apply settings"
        svc.bus.emit("update", f"UPDATE AFTER CYCLE ({what}) requested by {s['username']}")
        return svc.pm.drain(ids, body.mode, body.interval_sec)

    @app.post("/api/workers/update/cancel")
    async def cancel_update(s: Mut):
        n = svc.pm.cancel_drain()
        return {"cancelled": n}

    @app.post("/api/workers/stop-queue/cancel")
    async def cancel_stop_queue(s: Mut):
        return {"cancelled": svc.pm.cancel_stop_queue()}

    @app.post("/api/workers/queue/cancel")
    async def cancel_start_queue(s: Mut):
        n = svc.pm.cancel_queue()
        return {"cancelled": n}

    @app.post("/api/workers/stop")
    async def workers_stop(body: GroupsSelect, s: Mut):
        ids = _select_groups(body) if not body.all else [g["id"] for g in svc.store.list_groups()]
        svc.bus.emit("worker_stopped", f"STOP requested by {s['username']} for {len(ids)} group(s)")
        if body.interval_sec >= 60 and len(ids) > 1:
            return svc.pm.queue_stop(ids, body.interval_sec)
        return await svc.pm.stop_many(ids)

    @app.post("/api/workers/restart")
    async def workers_restart(body: GroupsSelect, s: Mut):
        if not body.confirm:
            raise StoreError("RESTART потребує підтвердження (confirm)")
        ids = _select_groups(body)
        if body.all:
            ids = [g for g in ids if svc.pm.is_active(g)]
        svc.bus.emit(
            "worker_restart", f"RESTART requested by {s['username']} for {len(ids)} group(s)"
        )
        return await svc.pm.restart_many(ids)

    @app.get("/api/workers/{group_id}/log")
    async def worker_log(group_id: int, _s: User, limit: int = 200):
        return {"lines": svc.pm.tail(group_id, min(max(limit, 1), 400))}

    # MARK: VAR airdrop checklist (2026-12-01): the operator signs the VAR Airdrop T&C by hand in
    # the Omni app for every account and ticks it here; nothing is sent to Omni

    @app.get("/api/var-terms")
    async def var_terms(_s: User):
        marks = svc.db.get_setting(VAR_TERMS, {}) or {}
        return [
            {
                "id": a["id"],
                "name": a["name"],
                "address": a["address"],
                "group": a["group_name"],
                **(marks.get(str(a["id"])) or {"at": None, "by": None}),
            }
            for a in svc.store.list_accounts()
        ]

    @app.put("/api/var-terms/{account_id}")
    async def set_var_terms(account_id: int, body: Annotated[VarTermsIn, Body()], s: Mut):
        if not any(a["id"] == account_id for a in svc.store.list_accounts()):
            raise StoreError("Account не знайдено", status=404)
        marks = svc.db.get_setting(VAR_TERMS, {}) or {}
        if body.done:
            marks[str(account_id)] = {"at": time.time(), "by": s["username"]}
        else:
            marks.pop(str(account_id), None)
        svc.db.set_setting(VAR_TERMS, marks)
        svc.bus.notify("var_terms")
        return {"ok": True}

    # MARK: Positions

    @app.get("/api/positions")
    async def positions(_s: User):
        out = []
        for a in svc.store.list_accounts():
            for p in a["positions"]:
                out.append(
                    {
                        **p,
                        "account": a["name"],
                        "account_id": a["id"],
                        "group": a["group_name"],
                        "timestamp": a["last_sync"],
                    }
                )
        return out

    # MARK: Close

    def _close_ids(body: CloseIn) -> list[int]:
        return (
            [a["id"] for a in svc.store.list_accounts()]
            if body.all
            else list(dict.fromkeys(body.account_ids))
        )

    @app.post("/api/close/preview")
    async def close_preview(body: CloseIn, _s: User):
        return svc.actions.preview(_close_ids(body))

    @app.post("/api/close")
    async def close(body: CloseIn, s: Mut):
        expected = "CLOSE ALL" if body.all else "CLOSE"
        if body.confirm != expected:
            raise StoreError(f"Для підтвердження введіть {expected}")
        job = svc.actions.start_close(_close_ids(body), kind="close_all" if body.all else "close")
        svc.bus.emit(
            "emergency_close" if body.all else "close",
            f"{expected} confirmed by {s['username']}",
            level="warning",
        )
        return job.as_json()

    # MARK: Deposits (operator-initiated; withdrawals are intentionally not available)

    # MARK: Rebalance (stage 1: exchange addresses + plan, nothing is moved yet)

    @app.get("/api/rebalance/addresses")
    async def rebalance_addresses(_s: User):
        return [
            {
                "account_id": r["id"],
                "name": r["name"],
                "exchange": r["cex_name"],
                "address": r["cex_addr"],
            }
            for r in svc.db.all(
                "SELECT id, name, cex_name, cex_addr FROM accounts ORDER BY name COLLATE NOCASE"
            )
        ]

    @app.post("/api/rebalance/addresses")
    async def rebalance_set_addresses(body: AddressesIn, s: Mut):
        rows = parse_addresses(svc.store, body.text)
        preview = [r.__dict__ for r in rows]
        if not body.confirm:
            return {"rows": preview, "saved": 0}
        n = save_addresses(svc.store, rows)
        svc.bus.emit(
            "config_changed", f"Exchange addresses set for {n} account(s) by {s['username']}"
        )
        return {"rows": preview, "saved": n}

    @app.get("/api/rebalance/plan")
    async def rebalance_get_plan(
        _s: User,
        mode: str = "avg",
        minimum: float | None = None,
        threshold: float = 15,
        group_id: int | None = None,
    ):
        # USDC already on the exchanges is part of the capital the average is taken over
        # (the same figure "distribute" uses), otherwise empty accounts look like a tiny average
        return rebalance_plan(
            svc.store,
            mode=mode,
            minimum=None if minimum is None else Decimal(str(minimum)),
            threshold=Decimal(str(threshold)),
            extra_funds=await svc.rebalancer.exchange_funds(),
            group_id=group_id,
        )

    @app.get("/api/rebalance/exchanges")
    async def rebalance_exchanges(_s: User):
        return keys_status(svc.db)

    @app.put("/api/rebalance/exchanges/{name}")
    async def rebalance_set_keys(name: str, body: ExchangeKeysIn, s: Mut):
        save_keys(svc.db, name, body.api_key, body.secret, body.passphrase)
        for v in (body.api_key, body.secret, body.passphrase):
            if v.strip():
                svc.bus.add_secret(v.strip())
        svc.bus.emit("config_changed", f"{name} API key saved by {s['username']}", level="warning")
        return keys_status(svc.db)

    @app.delete("/api/rebalance/exchanges/{name}")
    async def rebalance_delete_keys(name: str, s: Mut):
        if name not in EXCHANGES:
            raise StoreError("Біржа: " + ", ".join(EXCHANGES), status=404)
        delete_keys(svc.db, name)
        svc.bus.emit("config_changed", f"{name} API key removed by {s['username']}")
        return keys_status(svc.db)

    @app.post("/api/rebalance/transfer/preview")  # POST: signed exchange calls, CSRF-checked
    async def rebalance_transfer_preview(
        _s: Mut, src: str = "bitget", dst: str = "mexc", network: str = "arbitrum"
    ):
        return await svc.rebalancer.transfer_preview(src, dst, network)

    @app.post("/api/rebalance/exchanges/check")
    async def rebalance_check_exchanges(_s: Mut):
        return await svc.rebalancer.exchanges_check()

    @app.post("/api/rebalance/jobs/{job_id}/{action}")
    async def rebalance_control(job_id: str, action: str, s: Mut):
        return svc.rebalancer.control(job_id, action, author=s["username"]).as_json()

    @app.get("/api/rebalance/current")
    async def rebalance_current(_s: User):
        # the page shows the running (or last) job after a reload / reopening the tab, and the
        # top-ups queued behind it
        jobs = sorted(svc.rebalancer.jobs.values(), key=lambda j: j.started_at)
        queued = [j.as_json() for j in jobs if j.status == "queued"]
        shown = next((j for j in jobs if j.status == "running"), None)
        shown = shown or next((j for j in reversed(jobs) if j.status != "queued"), None)
        if shown is None:
            return queued[0] if queued else None
        return {**shown.as_json(), "queued": queued}

    @app.get("/api/rebalance/history")
    async def rebalance_history(_s: User, days: int = 60):
        return rebalance_runs(svc.db, time.time() - max(1, min(days, 365)) * 86400)

    @app.get("/api/rebalance/gas")
    async def rebalance_gas(_s: User):
        return await svc.rebalancer.gas_overview()

    @app.post("/api/rebalance/run")
    async def rebalance_run(body: RebalanceRunIn, s: Mut):
        _refuse_during_update()
        expected = {
            "collect": "COLLECT",
            "distribute": "DISTRIBUTE",
            "withdraw_all": "WITHDRAW ALL",
            "transfer": "TRANSFER",
            "gas": "GAS",
        }[body.stage]
        if body.confirm != expected:
            raise StoreError(f"Для підтвердження введіть {expected}")
        if body.stage == "gas":
            if body.eth is None:
                raise StoreError("Вкажіть, скільки ETH на гаманець")
            job = await svc.rebalancer.start_gas(
                body.account_ids, Decimal(str(body.eth)), author=s["username"]
            )
            return job.as_json()
        if body.stage == "transfer":
            job = await svc.rebalancer.start_transfer(
                body.src,
                body.dst,
                body.address,
                None if body.amount is None else Decimal(str(body.amount)),
                author=s["username"],
                network=body.network,
            )
            return job.as_json()
        if body.stage == "distribute" and body.topups:
            ids = [t.account_id for t in body.topups]
            if len(set(ids)) != len(ids):
                raise StoreError("Один account вказано двічі")
            job = await svc.rebalancer.start(
                "distribute",
                author=s["username"],
                topups={t.account_id: Decimal(str(t.amount)) for t in body.topups},
                pause_min=body.pause_min,
                source=body.source or None,
            )
            return job.as_json()
        if body.stage == "distribute" and body.account_ids:
            job = await svc.rebalancer.start(
                "distribute",
                author=s["username"],
                account_ids=body.account_ids,
                max_amount=None if body.max_amount is None else Decimal(str(body.max_amount)),
                source=body.source or None,
            )
            return job.as_json()
        if body.stage == "withdraw_all":
            job = await svc.rebalancer.start(
                "withdraw_all",
                author=s["username"],
                account_ids=body.account_ids or None,
                max_amount=None if body.max_amount is None else Decimal(str(body.max_amount)),
            )
            return job.as_json()
        job = await svc.rebalancer.start(
            body.stage,
            author=s["username"],
            jitter=Decimal(str(body.jitter)),
            mode=body.mode,
            minimum=None if body.minimum is None else Decimal(str(body.minimum)),
            threshold=Decimal(str(body.threshold)),
            group_id=body.group_id,
            source=(body.source or None) if body.stage == "distribute" else None,
        )
        return job.as_json()

    @app.post("/api/deposits/preview")
    async def deposit_preview(body: DepositIn, _s: Mut):
        return await svc.deposits.preview(body.account_ids, body.mode, body.value)

    @app.post("/api/deposits")
    async def deposit_start(body: DepositIn, s: Mut):
        if body.confirm != "DEPOSIT":
            raise StoreError("Для підтвердження введіть DEPOSIT")
        _refuse_during_update()
        job = svc.deposits.start(body.account_ids, body.mode, body.value, author=s["username"])
        return job.as_json()

    @app.get("/api/jobs/{job_id}")
    async def job(job_id: str, _s: User):
        j = (
            svc.actions.jobs.get(job_id)
            or svc.deposits.jobs.get(job_id)
            or svc.rebalancer.jobs.get(job_id)
            or svc.importer.jobs.get(job_id)
        )
        if not j:
            raise StoreError("Job не знайдено", status=404)
        return j.as_json()

    # MARK: Strategy

    @app.get("/api/strategy")
    async def get_strategy(_s: User):
        accounts = svc.store.list_accounts()
        return {
            "version": svc.store.current_version(),
            "group_profiles": svc.store.group_profiles(),
            "group_list": [
                {
                    "id": g["id"],
                    "name": g["name"],
                    "status": g["status"],
                    "profile": g["profile"],
                    "restart_required": g["restart_required"],
                    "accounts": [a["name"] for a in g["accounts"] if a["enabled"]],
                    "balances": [
                        a["balance"]
                        for a in accounts
                        if a["group_id"] == g["id"] and a["enabled"] and a["balance"] is not None
                    ],
                }
                for g in svc.store.list_groups()
            ],
            "params": st.PARAMS,
            "defaults": st.defaults(),
            "starting": st.STARTING_STRATEGY,
        }

    @app.post("/api/strategy/preview")
    async def strategy_preview(body: StrategyIn, _s: User):
        return svc.store.preview(body.profiles, body.default, body.groups)

    @app.post("/api/strategy/apply")
    async def strategy_apply(body: StrategyApply, s: Mut):
        if not body.confirm:
            raise StoreError("Зміна strategy потребує підтвердження (confirm)")
        preview = svc.store.preview(body.profiles, body.default, body.groups)
        version = svc.store.apply(
            body.profiles,
            body.default,
            body.groups,
            base_version=body.base_version,
            author=s["username"],
            note=body.note,
        )
        restarting: list[dict[str, Any]] = []
        restart_error = None
        if body.restart and preview["restart_required"]:
            # after the cycle: each group finishes its trade, then starts with the new settings
            # (a hard restart closed every open trade at once, 2026-10-27)
            try:
                svc.pm.drain([g["id"] for g in preview["restart_required"]], "restart")
                restarting = preview["restart_required"]
            except WorkerError as e:
                restart_error = str(e)
        svc.bus.emit(
            "config_changed",
            f"Strategy v{version['id']} applied by {s['username']}"
            + (
                f" — restart after the current trade: {', '.join(g['name'] for g in restarting)}"
                if restarting
                else ""
            ),
            level="warning",
        )
        svc.bus.notify("strategy")
        return {
            "version": version,
            "restarting": restarting,
            "restart_required": [] if restarting else preview["restart_required"],
            "restart_error": restart_error,
        }

    @app.get("/api/strategy/versions")
    async def versions(_s: User):
        return svc.store.list_versions()

    @app.get("/api/strategy/versions/{version_id}")
    async def version(version_id: int, _s: User):
        return svc.store.get_version(version_id)

    # MARK: Events / SSE

    @app.get("/api/events")
    async def events(
        _s: User,
        limit: int = 200,
        before: int | None = None,
        level: str | None = None,
        account: str | None = None,
        event: str | None = None,
        worker: str | None = None,
    ):
        where, params = [], []
        for col, val in (
            ("level", level),
            ("account", account),
            ("event", event),
            ("worker", worker),
        ):
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        if before:
            where.append("id < ?")
            params.append(before)
        sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(min(max(limit, 1), 1000))
        return svc.db.all(sql, tuple(params))

    @app.get("/api/stream")
    async def stream(request: Request, _s: User):
        q = svc.bus.subscribe()

        async def gen() -> AsyncIterator[str]:
            try:
                yield "event: hello\ndata: {}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        yield await asyncio.wait_for(q.get(), timeout=15)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                svc.bus.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
        )

    # MARK: Stats (volume and cost)

    @app.get("/api/stats")
    async def stats(_s: User, period: str = "day"):
        if period not in ("day", "week"):
            raise StoreError("period: day або week")
        return svc.stats.report(period)

    @app.get("/api/stats/prefarm")
    async def stats_prefarm(_s: User):
        return {**svc.stats.prefarm_report(), "actual": svc.db.get_setting("prefarm_actual")}

    @app.put("/api/stats/prefarm/actual")
    async def set_prefarm_actual(body: PrefarmActualIn, s: Mut):
        if body.cost is None:
            svc.db.delete_setting("prefarm_actual")
        else:
            svc.db.set_setting(
                "prefarm_actual",
                {"cost": body.cost, "note": body.note.strip(), "at": time.time()},
            )
        svc.bus.emit(
            "config_changed", f"Pre-farm actual cost set to {body.cost} by {s['username']}"
        )
        return {"ok": True}

    @app.get("/api/skew")
    async def skew(_s: User, days: int = 1):
        now = time.time()
        since = day_start(now) - (min(max(days, 1), 400) - 1) * 86400
        events = svc.store.db.all(
            "SELECT ts, worker, message FROM events WHERE ts >= ? AND message LIKE 'Trend %' "
            "ORDER BY ts, id",
            (since - 6 * 3600,),
        )
        holdings: dict[tuple[str, str], dict[str, float]] = {}
        for a in svc.store.list_accounts():
            for p in a["positions"]:
                if not a["group_name"]:
                    continue
                h = holdings.setdefault((a["group_name"], p["symbol"]), {"long": 0.0, "short": 0.0})
                mark = p.get("mark_price") or p.get("entry_price") or 0
                h["long" if p["side"] == "long" else "short"] += float(p["size"]) * float(mark)
        prices = {s: [(ts, Decimal(p)) for ts, p in rows] for s, rows in svc.prices.prices.items()}
        return skew_report(events, prices, holdings, now, since)

    @app.get("/api/stats/tests")
    async def stats_tests(_s: User):
        return svc.stats.tests_report()

    @app.post("/api/stats/refresh")
    async def stats_refresh(_s: Mut):
        return {"started": svc.stats.request_refresh()}

    # MARK: Competition (Omni supports status + opt-in)

    @app.get("/api/competition")
    async def competition(_s: User):
        accounts = [a for a in svc.store.list_accounts() if a["enabled"]]
        sem = asyncio.Semaphore(3)

        async def one(a: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                try:
                    return {
                        "id": a["id"],
                        "name": a["name"],
                        "status": await svc.gateway.competition_status(
                            svc.store.account_secrets(a["id"])
                        ),
                    }
                except Exception as e:
                    return {"id": a["id"], "name": a["name"], "error": svc.bus.clean(str(e))[:300]}

        return await asyncio.gather(*(one(a) for a in accounts))

    @app.post("/api/competition/join")
    async def competition_join(body: CompetitionJoin, s: Mut):
        if not body.confirm:
            raise StoreError("Потрібне підтвердження")
        results = []
        for acc_id in body.account_ids:
            acc = svc.store.get_account(acc_id)
            try:
                await svc.gateway.competition_join(svc.store.account_secrets(acc_id))
                results.append({"id": acc_id, "ok": True})
                svc.bus.emit(
                    "log", f"Joined Omni competition ({s['username']})", account=acc["name"]
                )
            except Exception as e:
                results.append({"id": acc_id, "ok": False, "error": svc.bus.clean(str(e))[:300]})
        return results

    # MARK: Settings

    @app.get("/api/settings")
    async def get_settings(_s: User):
        return {
            "captcha_key_set": svc.db.get_setting("captcha_key_enc") is not None,
            "solver": "astrum" if svc.db.get_setting("captcha_key_enc") else "shared",
            "telemetry": "disabled",
            "restart_policy": {
                "max_restarts": svc.settings.max_restarts,
                "backoff_sec": svc.settings.restart_backoff_sec,
                "window_sec": svc.settings.restart_window_sec,
            },
            "stop_timeout_sec": svc.settings.stop_timeout_sec,
            "monitor_interval_sec": svc.settings.monitor_interval_sec,
            "telegram": svc.notifier.config(),
        }

    @app.put("/api/settings/telegram")
    async def set_telegram(body: TelegramIn, s: Mut):
        svc.notifier.update(
            token=body.token,
            chat_id=body.chat_id,
            categories=body.categories,
            summary_hours=body.summary_hours,
            enabled=body.enabled,
            remove=body.remove,
        )
        svc.bus.emit(
            "config_changed",
            f"Telegram alerts {'removed' if body.remove else 'updated'} by {s['username']}",
        )
        return svc.notifier.config()

    @app.post("/api/settings/telegram/test")
    async def test_telegram(_s: Mut):
        try:
            await svc.notifier.test()
        except StoreError:
            raise
        except Exception as e:
            raise StoreError(
                f"Не вдалося надіслати: {svc.bus.clean(str(e))[:200]}", status=502
            ) from None
        return {"ok": True}

    async def telegram_summary() -> str:
        """Main groups; strategy tests (section "test") follow as a separate message (split on
        MESSAGE_BREAK by the notifier), so the farm's cost per $10k is the main groups' only."""
        import html

        all_accounts = svc.store.list_accounts()
        all_groups = svc.store.list_groups()
        tests = {g["name"] for g in all_groups if g.get("section") == "test"}
        # no reload here: closed trades are loaded right after each close (stats.request_accounts)
        # and the hourly refresh covers the rest; a full reload took ~5 min (a /summary waited)
        if not svc.stats.updated_at:
            await svc.stats.refresh()
        # the Stats page's own day rows: Omni's ledger, each group up to its last complete close
        start = day_start(time.time())  # the trading day: since the last 23:30
        today = day_label(time.time())
        day_rows = [r for r in svc.stats.report("day")["rows"] if r["period"] == today]
        totals = svc.stats.group_totals(start)

        def part(test: bool) -> list[str]:
            groups = [g for g in all_groups if (g["name"] in tests) == test]
            names = {g["name"] for g in groups}
            accounts = [a for a in all_accounts if (a.get("group_name") in tests) == test]
            running = sum(1 for g in groups if g["status"] == "running")
            errors = [g["name"] for g in groups if g["status"] in ("error", "orphaned")]
            balance = sum(float(a["balance"]) for a in accounts if a["balance"] is not None)
            upnl = sum(
                float(a["unrealized_pnl"]) for a in accounts if a["unrealized_pnl"] is not None
            )
            positions = sum(len(a["positions"]) for a in accounts)
            rows = [r for r in day_rows if (r.get("segment") == "test") == test]
            volume = sum(float(r["volume"]) for r in rows)
            burn = sum(float(r["burn"]) for r in rows)
            moves = sum(float(r["move_fees"]) for r in rows)
            per10k = burn / volume * 10000 if volume else 0.0
            groups_map = {k: v for k, v in svc.stats.groups().items() if k in names}
            check = worker_deltas(svc.db, start, svc.stats.complete, groups_map)
            notional = sum(
                abs(float(p["size"]) * float(p.get("mark_price") or p["entry_price"]))
                for a in accounts
                for p in a["positions"]
            )
            # open hedges valued at one mark per symbol: no jump from legs synced minutes apart
            open_upnl = upnl - float(one_mark_upnl_error(accounts))
            lines = [
                "🧪 <b>Тестові групи</b>" if test else "📊 <b>Omni зведення · основні групи</b>",
                f"Групи: {running}/{len(groups)} працюють"
                + (f" · помилка: {html.escape(', '.join(errors))}" if errors else ""),
                f"Баланс: ${balance:,.2f} · позицій: {positions} · uPnL: {upnl:+,.2f}",
                f"Сьогодні (з 23:30), закриті угоди: обсяг ${volume:,.0f} · "
                f"витрати ${burn + moves:,.2f}"
                + (f" (угоди ${burn:,.2f} + рух коштів ${moves:,.2f})" if moves else "")
                + f" · на $10k ${per10k:.2f}",
                check_line(burn, check),
                f"У відкритих угодах: ${notional:,.0f} · uPnL {open_upnl:+,.2f}",
            ]
            per_group = sorted(
                (
                    (float(t["burn"]) / float(t["volume"]) * 10000, name)
                    for name, t in totals.items()
                    if name in names
                    and float(t["volume"]) >= (1 if test else SUMMARY_GROUP_MIN_VOLUME)
                ),
                reverse=True,
            )
            if test:
                for v, n in sorted(per_group, key=lambda x: x[1]):
                    t = totals[n]
                    lines.append(
                        f"{html.escape(n)}: обсяг ${float(t['volume']):,.0f} · "
                        f"витрати ${float(t['burn']):,.2f} · на $10k ${v:.2f}"
                    )
            elif per_group:
                lines.append(
                    "Найдорожчі групи (на $10k): "
                    + ", ".join(f"{html.escape(n)} ${v:.2f}" for v, n in per_group[:3])
                )
            return lines

        text = "\n".join(part(False))
        if tests:
            text += MESSAGE_BREAK + "\n".join(part(True))
        return text

    svc.notifier.summary = telegram_summary

    # MARK: Telegram commands (read-only)

    async def tg_status() -> str:
        import html

        accounts = svc.store.list_accounts()
        groups = svc.store.list_groups()
        by_status: dict[str, list[str]] = {}
        for g in groups:
            by_status.setdefault(g["status"], []).append(g["name"])
        positions = sum(len(a["positions"]) for a in accounts)
        holding = sorted({a["group_name"] for a in accounts if a["positions"] and a["group_name"]})
        problems = [a["name"] for a in accounts if a.get("last_error")]
        lines = ["🟢 <b>Стан</b>"]
        for status, names in sorted(by_status.items()):
            lines.append(f"{html.escape(status)}: {len(names)} — {html.escape(', '.join(names))}")
        lines.append(f"Позицій: {positions}" + (f" ({', '.join(holding)})" if holding else ""))
        if problems:
            lines.append(f"Accounts з помилкою: {html.escape(', '.join(problems[:10]))}")
        return "\n".join(lines)

    async def tg_refs() -> str:
        return refs_message(svc.store.list_accounts(), svc.db.get_setting(REF_CLAIMS, {}))

    async def tg_take(args: list[str], who: str) -> str:
        claims, reply = take_ref(
            svc.store.list_accounts(), svc.db.get_setting(REF_CLAIMS, {}), args, who, time.time()
        )
        svc.db.set_setting(REF_CLAIMS, claims)
        return reply

    async def tg_drop(args: list[str], who: str) -> str:
        claims, reply = drop_ref(
            svc.store.list_accounts(), svc.db.get_setting(REF_CLAIMS, {}), args
        )
        svc.db.set_setting(REF_CLAIMS, claims)
        return reply

    async def tg_balances() -> str:
        accounts = [a for a in svc.store.list_accounts() if a["balance"] is not None]
        ranked = sorted(accounts, key=lambda a: float(a["balance"]))
        total = sum(float(a["balance"]) for a in accounts)

        def row(a: dict[str, Any]) -> str:
            return f"{a['name']} ({a['group_name'] or '—'}) ${float(a['balance']):,.2f}"

        lines = [
            "💰 <b>Баланси</b>",
            f"Omni: ${total:,.2f} на {len(accounts)} accounts, "
            f"середній ${total / max(1, len(accounts)):,.2f}",
            "Найменші: " + " · ".join(row(a) for a in ranked[:5]),
            "Найбільші: " + " · ".join(row(a) for a in ranked[-5:][::-1]),
        ]
        for name in EXCHANGES:
            try:
                usdc = await svc.rebalancer.exchange_factory(name).usdc_balance()
                lines.append(f"{name.upper()}: ${float(usdc):,.2f} USDC")
            except Exception:
                lines.append(f"{name.upper()}: —")
        return "\n".join(lines)

    async def tg_today() -> str:
        import html

        if not svc.stats.updated_at:
            await svc.stats.refresh()
        start = day_start(time.time())
        totals = svc.stats.group_totals(start)
        lines = ["📈 <b>Сьогодні (з 23:30), закриті угоди по групах</b>"]
        ranked = sorted(
            totals.items(),
            key=lambda kv: (
                -(float(kv[1]["burn"]) / float(kv[1]["volume"])) if float(kv[1]["volume"]) else 0
            ),
        )
        for name, t in ranked:
            vol, burn = float(t["volume"]), float(t["burn"])
            if vol:
                lines.append(
                    f"{html.escape(name)}: ${vol / 1000:,.0f}k · ${burn:,.2f} · "
                    f"на $10k ${burn / vol * 10000:.2f}"
                )
        today = day_label(time.time())
        rows = [r for r in svc.stats.report("day")["rows"] if r["period"] == today]
        volume = sum(float(r["volume"]) for r in rows)
        burn = sum(float(r["burn"]) for r in rows)
        moves = sum(float(r["move_fees"]) for r in rows)
        per10k = burn / volume * 10000 if volume else 0.0
        lines.append(
            f"<b>Разом</b>: ${volume:,.0f} · ${burn + moves:,.2f}"
            + (f" (угоди ${burn:,.2f} + рух коштів ${moves:,.2f})" if moves else "")
            + f" · на $10k ${per10k:.2f}"
        )
        check = worker_deltas(svc.db, start, svc.stats.complete, svc.stats.groups())
        lines.append(check_line(burn, check))
        return "\n".join(lines)

    def when_loaded(reply: Callable[[], Awaitable[str]]) -> Callable[[], Awaitable[str]]:
        # right after a dashboard restart the histories load for ~5 min: answer now, not then
        async def answer() -> str:
            if not svc.stats.updated_at:
                return "⏳ Статистика ще завантажується після перезапуску дашборда (~5 хв). Спробуй трохи пізніше."
            return await reply()

        return answer

    daily = DailyReporter(svc.db, svc.store, svc.stats, svc.notifier)  # the day's recap at 23:30

    svc.notifier.commands = {
        "summary": ("зведення зараз (як щогодинне)", when_loaded(telegram_summary)),
        "status": ("групи, відкриті позиції, помилки", tg_status),
        "balances": ("найменші й найбільші баланси, USDC на біржах", tg_balances),
        "today": ("витрати й обсяг за сьогодні по групах", when_loaded(tg_today)),
        "refs": ("реф-посилання акаунтів з вільними запрошеннями", tg_refs),
        "take": ("взяти рефку в роботу (поширювати): /take m54", tg_take),
        "drop": ("повернути рефку з роботи: /drop m54", tg_drop),
    }
    points_report = PointsReporter(svc.db, svc.stats, svc.notifier).check
    costs_path = settings.runtime_dir / COSTS_FILE

    def after_stats_refresh() -> None:
        # realized cost per symbol for the workers' smart symbol choice, then the points report
        write_symbol_costs(svc.stats.history, costs_path)
        points_report()

    svc.stats.on_refreshed = after_stats_refresh

    @app.put("/api/settings/captcha-key")
    async def set_captcha(body: Annotated[CaptchaIn, Body()], s: Mut):
        svc.store.set_captcha_key(body.value)
        svc.bus.emit(
            "config_changed",
            f"Cloudflare solver key {'set' if body.value.strip() else 'removed'} "
            f"by {s['username']}",
            level="warning",
        )
        key = svc.store.captcha_key()
        if key:
            os.environ["CAPTCHA_KEY"] = key  # monitoring clients in this process
            svc.bus.add_secret(key)
        else:
            os.environ.pop("CAPTCHA_KEY", None)
        running = [
            {"id": g["id"], "name": g["name"]}
            for g in svc.store.list_groups()
            if g["status"] in ACTIVE_WORKER_STATES
        ]
        return {"captcha_key_set": key is not None, "restart_required": running}

    # MARK: Frontend (SPA)

    static = svc.settings.static_dir

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404)
        candidate = (static / path).resolve()
        if path and candidate.is_file() and static.resolve() in candidate.parents:
            return FileResponse(candidate)
        index = static / "index.html"
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return JSONResponse({"detail": "Frontend not built"}, status_code=404)

    return app
