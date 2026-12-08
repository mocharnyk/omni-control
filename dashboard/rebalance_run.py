# Rebalance execution (operator-initiated, one job at a time, stops on the first error):
#   collect:    Omni -> account wallet -> its exchange deposit address (accounts above target)
#   distribute: exchange -> account wallet -> Omni deposit (accounts below target)
#   withdraw_all: like collect, but the whole available balance of every account with an address
#                 (or of the chosen accounts), a few accounts at a time
#   transfer:     exchange -> exchange (e.g. Bitget -> MEXC, whose withdrawals cost ~$0.003);
#                 the destination address comes from the destination exchange's own API
#   gas:          exchange -> account wallets, native ETH on Arbitrum (gas for collect / withdraw)
# Funds are never lost on a failure: they sit in the wallet or on the exchange, and the job
# says where. Every money move is re-checked right before it happens (never trust the plan).
import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any

from .events import EventBus
from .exchanges import EXCHANGES as API_EXCHANGES
from .exchanges import NETWORKS, Exchange, ExchangeError, load_exchange
from .omni import OmniGateway
from .rebalance import FEE_RESERVE, plan
from .store import Store, StoreError

CENT = Decimal("0.01")
MIN_GAS_ETH = Decimal("0.00003")  # one ERC-20 transfer on Arbitrum costs far less
LOW_GAS_ETH = Decimal("0.0001")  # "needs gas" in the overview (a few transfers left)
MAX_GAS_ETH = Decimal("0.005")  # safety cap for one gas top-up
MAX_PER_ACCOUNT = Decimal(500)  # safety cap for a single move
MAX_TRANSFER = Decimal(20000)  # safety cap for one exchange -> exchange transfer
SPACING_SEC = (20, 60)
WALLET_WAIT_SEC = 20 * 60
WITHDRAW_ALL_PARALLEL = 4  # accounts in flight at once (each waits for Omni -> wallet)
EXCHANGE_WAIT_SEC = 45 * 60
POLL_SEC = 15


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_DOWN)


@dataclass
class RebalanceItem:
    account_id: int
    name: str
    amount: str
    exchange: str | None
    state: str = "pending"  # pending | waiting | working | ok | failed | skipped
    detail: str | None = None
    funds_at: str | None = None  # where the money is if the item stopped midway


@dataclass
class RebalanceJob:
    id: str
    kind: str  # rebalance_collect | rebalance_distribute | rebalance_withdraw_all | rebalance_transfer
    status: str = "running"  # queued: a top-up waiting for the job in progress to finish
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    items: list[RebalanceItem] = field(default_factory=list)
    spacing: tuple[int, int] | None = None  # pause between accounts (s); None = SPACING_SEC
    # operator: hold the queue before the next account / drop what has not started yet
    # (an account already being moved always finishes: money is never left half-way)
    paused: bool = False
    cancelled: bool = False
    source: str | None = None  # distribute: pay only from this exchange (None = the cheapest)

    # paused / cancelled are flipped by the operator while the queue awaits; read them through
    # these methods so the type checker does not treat an earlier check as still valid
    def is_paused(self) -> bool:
        return self.paused

    def is_cancelled(self) -> bool:
        return self.cancelled

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = sum(1 for i in self.items if i.state == "ok")
        data["failed"] = sum(1 for i in self.items if i.state == "failed")
        return data


class Rebalancer:
    def __init__(
        self,
        store: Store,
        gateway: OmniGateway,
        bus: EventBus,
        exchange_factory: Callable[[str], Exchange] | None = None,
    ):
        self.store = store
        self.gateway = gateway
        self.bus = bus
        self.exchange_factory = exchange_factory or (lambda n: load_exchange(store.db, n))
        self.jobs: dict[str, RebalanceJob] = {}
        self._lock = asyncio.Lock()
        self.spacing = SPACING_SEC
        self.poll: float = POLL_SEC
        self.wallet_wait = WALLET_WAIT_SEC
        self.exchange_wait = EXCHANGE_WAIT_SEC
        self.parallel = WITHDRAW_ALL_PARALLEL

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # MARK: Read-only

    async def exchanges_check(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in API_EXCHANGES:
            try:
                ex = self.exchange_factory(name)
                bal, net = await asyncio.gather(ex.usdc_balance(), ex.usdc_network())
                out[name] = {
                    "ok": True,
                    "usdc": str(bal),
                    "network": net.name,
                    "fee": str(net.fee),
                    "minimum": str(net.minimum),
                    "withdraw_enabled": net.withdraw_enabled,
                }
            except Exception as e:
                out[name] = {"ok": False, "error": self.bus.clean(f"{e}")[:300]}
        return out

    def _addresses(self) -> dict[int, tuple[str | None, str | None, str]]:
        return {
            r["id"]: (r["cex_name"], r["cex_addr"], r["address"])
            for r in self.store.db.all("SELECT id, cex_name, cex_addr, address FROM accounts")
        }

    def _require_stopped(self, account_id: int) -> None:
        acc = self.store.get_account(account_id)
        if acc.get("worker_status") in ("running", "starting", "stopping", "backoff"):
            raise StoreError(f"група {acc.get('group_name')} працює: зупиніть її")

    # MARK: Start

    async def exchange_funds(self, only: str | None = None) -> Decimal:
        """USDC already sitting on the configured exchanges (counts towards the average)."""
        total = Decimal(0)
        for name in [only] if only else API_EXCHANGES:
            try:
                total += await self.exchange_factory(name).usdc_balance()
            except Exception:
                continue  # not configured / unreachable: the per-item check reports it
        return total

    def withdraw_all_items(
        self, account_ids: list[int] | None = None, max_amount: Decimal | None = None
    ) -> list[RebalanceItem]:
        """Accounts with an exchange address (optionally only the chosen ones) and their whole
        balance (or at most max_amount, e.g. a test run); the real available amount is re-read
        from Omni right before each withdrawal."""
        wanted = set(account_ids) if account_ids else None
        items = []
        for a in self.store.list_accounts():
            if wanted is not None and a["id"] not in wanted:
                continue
            row = self.store.db.one(
                "SELECT cex_name, cex_addr FROM accounts WHERE id = ?", (a["id"],)
            )
            if not row or not row["cex_addr"] or a["balance"] is None:
                continue
            amount = _cents(Decimal(str(a["balance"])))
            if max_amount is not None:
                amount = min(amount, max_amount)
            if amount > 0:
                items.append(RebalanceItem(a["id"], a["name"], str(amount), row["cex_name"]))
        if wanted is not None and len(items) != len(wanted):
            missing = wanted - {i.account_id for i in items}
            names = {a["id"]: a["name"] for a in self.store.list_accounts()}
            raise StoreError(
                "Без адреси біржі або балансу: "
                + ", ".join(names.get(i, str(i)) for i in sorted(missing))
            )
        return items

    async def start_withdraw(self, amounts: dict[int, Decimal], *, author: str) -> RebalanceJob:
        """Withdraw a chosen amount from each account (Omni -> wallet -> its exchange address),
        a few at a time like "withdraw all": the "sum from the richest" plan."""
        if self.busy:
            raise StoreError("Ребаланс уже виконується", status=409)
        accs = {a["id"]: a for a in self.store.list_accounts()}
        addr = self._addresses()
        items = []
        for aid, amount in amounts.items():
            if aid not in accs:
                raise StoreError(f"Невідомий account {aid}")
            if not addr.get(aid, (None, None, None))[1]:
                raise StoreError(f"{accs[aid]['name']}: немає адреси біржі")
            self._require_stopped(aid)
            amount = min(_cents(amount), MAX_PER_ACCOUNT)
            if amount > 0:
                items.append(RebalanceItem(aid, accs[aid]["name"], str(amount), addr[aid][0]))
        if not items:
            raise StoreError("Нічого виводити")
        job = RebalanceJob(id=uuid.uuid4().hex[:12], kind="rebalance_withdraw", items=items)
        self.jobs[job.id] = job
        asyncio.create_task(self._run(job, self._collect, author), name=f"rebalance-{job.id}")
        return job

    async def start(
        self,
        stage: str,
        *,
        author: str,
        account_ids: list[int] | None = None,
        max_amount: Decimal | None = None,
        jitter: Decimal = Decimal(0),
        topups: dict[int, Decimal] | None = None,
        pause_min: float | None = None,
        source: str | None = None,
        **plan_args: Any,
    ) -> RebalanceJob:
        if source and source not in API_EXCHANGES:
            raise StoreError("Біржа: " + ", ".join(API_EXCHANGES))
        # a top-up while another job runs goes to the end of the queue (the operator need not
        # wait); every other stage still needs the rebalancer idle
        if self.busy and stage != "distribute":
            raise StoreError("Ребаланс уже виконується", status=409)
        if stage == "withdraw_all":
            items = self.withdraw_all_items(account_ids, max_amount)
            if not items:
                raise StoreError("Немає accounts з адресою біржі і балансом")
            running = []
            for it in items:
                try:
                    self._require_stopped(it.account_id)
                except StoreError:
                    running.append(it.name)
            if running:
                raise StoreError("Спершу зупиніть групи цих accounts: " + ", ".join(running))
            job = RebalanceJob(id=uuid.uuid4().hex[:12], kind="rebalance_withdraw_all", items=items)
            self.jobs[job.id] = job
            asyncio.create_task(self._run(job, self._collect, author), name=f"rebalance-{job.id}")
            return job
        if stage == "distribute" and account_ids and not topups:
            # test / manual top-up: exactly max_amount to each chosen account, no plan
            if not max_amount or max_amount <= 0:
                raise StoreError("Вкажіть суму поповнення")
            topups = dict.fromkeys(account_ids, max_amount)
        if stage == "distribute" and topups:
            # manual top-ups: own amount per account, one after another, no plan
            names = {a["id"]: a["name"] for a in self.store.list_accounts()}
            unknown = [i for i in topups if i not in names]
            if unknown:
                raise StoreError(f"Невідомі accounts: {unknown}")
            if any(v <= 0 for v in topups.values()):
                raise StoreError("Вкажіть суму поповнення для кожного account")
            job = RebalanceJob(
                id=uuid.uuid4().hex[:12],
                kind="rebalance_distribute",
                items=[
                    RebalanceItem(i, names[i], str(min(_cents(v), MAX_PER_ACCOUNT)), None)
                    for i, v in topups.items()
                ],
                # e.g. spread over the night: the pause +-20 % so the moves are not on a grid
                spacing=(int(pause_min * 48), int(pause_min * 72)) if pause_min else None,
                source=source or None,
            )
            self.jobs[job.id] = job
            asyncio.create_task(
                self._run(job, self._distribute, author), name=f"rebalance-{job.id}"
            )
            return job
        if stage not in ("collect", "distribute"):
            raise StoreError("Етап: collect, distribute або withdraw_all")
        if stage == "distribute":
            plan_args["extra_funds"] = await self.exchange_funds(source)
        p = plan(self.store, **plan_args)
        # distribution tops up what is missing to the target, paid from the exchanges' real
        # balances (after a collect the donors no longer show a surplus in the plan)
        key = "send" if stage == "collect" else "need"
        rows = [it for it in p["items"] if Decimal(it[key]) > 0]
        if not rows:
            raise StoreError(
                "За планом нікому нічого не треба"
                if stage == "distribute"
                else "Немає надлишку для збору"
            )

        # distribution can only hand out what is on the exchanges (donors that keep their surplus,
        # e.g. no gas, still count in the average): scale every top-up down to fit
        scale = Decimal(1)
        if stage == "distribute":
            funds = Decimal(str(plan_args.get("extra_funds") or 0))
            wanted = sum((Decimal(it[key]) for it in rows), Decimal(0))
            usable = funds - FEE_RESERVE * len(rows) - jitter * len(rows)
            if wanted > 0 and usable < wanted:
                scale = max(usable, Decimal(0)) / wanted

        def amount(it: dict[str, Any]) -> Decimal:
            value = Decimal(it[key]) * scale
            if stage == "distribute" and jitter > 0:
                # not cent-equal balances: each top-up lands within +-jitter of the target
                j = float(jitter)
                value += Decimal(str(round(random.uniform(-j, j), 2)))
            return min(max(_cents(value), CENT), MAX_PER_ACCOUNT)

        job = RebalanceJob(
            id=uuid.uuid4().hex[:12],
            kind=f"rebalance_{stage}",
            items=[
                RebalanceItem(it["account_id"], it["name"], str(amount(it)), it["exchange"])
                for it in rows
            ],
            source=source if stage == "distribute" else None,
        )
        self.jobs[job.id] = job
        runner = self._collect if stage == "collect" else self._distribute
        asyncio.create_task(self._run(job, runner, author), name=f"rebalance-{job.id}")
        return job

    async def _run(self, job: RebalanceJob, runner, author: str) -> None:
        if self._lock.locked():
            job.status = "queued"
            for item in job.items:
                item.detail = "у черзі: почнеться після поточного розподілу"
            self._progress(job)
        async with self._lock:  # FIFO: queued top-ups run in the order they were added
            if job.status == "queued":
                job.status = "running"
                job.started_at = time.time()
            total = sum((Decimal(i.amount) for i in job.items), Decimal(0))
            what = {
                "rebalance_collect": "COLLECT",
                "rebalance_distribute": "DISTRIBUTE",
                "rebalance_withdraw_all": "WITHDRAW ALL",
                "rebalance_withdraw": "WITHDRAW",
                "rebalance_transfer": "TRANSFER",
                "rebalance_gas": "GAS",
            }[job.kind]
            money = f"{total} ETH" if job.kind == "rebalance_gas" else f"${total}"
            self.bus.emit(
                "rebalance",
                f"REBALANCE {what} started by {author}: {len(job.items)} account(s), {money}",
                level="warning",
            )
            done = 0
            try:
                if job.kind in ("rebalance_withdraw_all", "rebalance_withdraw"):
                    await self._run_parallel(job, runner)
                    todo: list[RebalanceItem] = []
                else:
                    todo = job.items
                for item in todo:
                    if job.status != "running" or job.cancelled:
                        item.state, item.detail = (
                            "skipped",
                            "скасовано оператором"
                            if job.cancelled
                            else "черга зупинена через попередню помилку",
                        )
                        continue
                    if done:
                        wait = random.randint(*(job.spacing or self.spacing))
                        until = time.strftime("%H:%M", time.localtime(time.time() + wait))
                        item.state, item.detail = (
                            "waiting",
                            f"пауза {wait // 60} хв {wait % 60} с, до {until}",
                        )
                        self._progress(job)
                        end = time.monotonic() + wait
                        while not job.is_cancelled() and time.monotonic() < end:
                            await asyncio.sleep(min(2, max(0, end - time.monotonic())))
                    if job.is_paused() and not job.is_cancelled():
                        item.state, item.detail = "waiting", "черга на паузі"
                        self._progress(job)
                        while job.is_paused() and not job.is_cancelled():
                            await asyncio.sleep(2)
                    if job.is_cancelled():
                        item.state, item.detail = "skipped", "скасовано оператором"
                        self._progress(job)
                        continue
                    item.state = "working"
                    self._progress(job)
                    try:
                        await runner(job, item)
                    except Exception as e:
                        item.state = "failed"
                        item.detail = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
                        job.status = "failed"
                        where = f" · кошти: {item.funds_at}" if item.funds_at else ""
                        self.bus.emit(
                            "rebalance",
                            f"Rebalance FAILED: {item.detail}{where}",
                            account=item.name,
                            level="error",
                        )
                        self._progress(job)
                        continue
                    done += 1
                    item.state = "ok"
                    self.bus.emit(
                        "rebalance", f"Rebalance {item.detail}", account=item.name, level="success"
                    )
                    self._progress(job)
                if job.status == "running":
                    job.status = "cancelled" if job.cancelled else "done"
            except Exception as e:
                job.status = "failed"
                self.bus.emit("rebalance", f"REBALANCE aborted: {e}", level="error")
            finally:
                job.finished_at = time.time()
                self._progress(job)
                ok = sum(1 for i in job.items if i.state == "ok")
                self.bus.emit(
                    "rebalance",
                    f"REBALANCE {what} finished: {ok}/{len(job.items)}",
                    level="success" if job.status == "done" else "error",
                )
                self.bus.notify("accounts")

    async def _run_parallel(self, job: RebalanceJob, runner) -> None:
        """A few items at a time, starts spaced out. An error that left money halfway stops new
        items (the ones in flight finish); an account where nothing moved is just reported."""
        sem = asyncio.Semaphore(max(1, self.parallel))
        failed: list[RebalanceItem] = []

        async def one(item: RebalanceItem, delay: float) -> None:
            await asyncio.sleep(delay)
            async with sem:
                if job.status != "running":
                    item.state, item.detail = "skipped", "черга зупинена через попередню помилку"
                    self._progress(job)
                    return
                item.state, item.detail = "working", None
                self._progress(job)
                try:
                    await runner(job, item)
                except Exception as e:
                    item.state = "failed"
                    item.detail = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
                    failed.append(item)
                    # money stuck halfway: stop; nothing moved (no gas, open positions): go on
                    if item.funds_at:
                        job.status = "failed"
                    where = f" · кошти: {item.funds_at}" if item.funds_at else ""
                    self.bus.emit(
                        "rebalance",
                        f"Rebalance FAILED: {item.detail}{where}",
                        account=item.name,
                        level="error",
                    )
                    self._progress(job)
                    return
                item.state = "ok"
                self.bus.emit(
                    "rebalance", f"Rebalance {item.detail}", account=item.name, level="success"
                )
                self._progress(job)

        delays, t = [], 0.0
        for _ in job.items:
            delays.append(t)
            t += random.randint(*self.spacing) / max(1, self.parallel)
        for item in job.items:
            item.state, item.detail = "pending", "у черзі"
        await asyncio.gather(*(one(it, d) for it, d in zip(job.items, delays, strict=True)))
        if failed:
            job.status = "failed"

    def _progress(self, job: RebalanceJob) -> None:
        self.bus.broadcast("job", job.as_json())

    async def _wallet(self, secrets) -> tuple[Decimal, Decimal | None]:
        b = await asyncio.wait_for(self.gateway.deposit_balances(secrets), timeout=120)
        return Decimal(str(b.wallet)), (None if b.native is None else Decimal(str(b.native)))

    async def _retry(self, call: Awaitable[Any], item: RebalanceItem, what: str) -> Any:
        """One check of a wait after the money was sent: a passing error (MEXC "outside of the
        recvWindow", a timeout, an RPC hiccup) is shown and the next poll tries again, instead
        of failing the item with the money halfway (02.11: m57 stuck on the wallet). None = no
        answer this time; the deadline of the wait still applies."""
        try:
            return await call
        except Exception as e:
            item.detail = self.bus.clean(f"{what}: {type(e).__name__}: {e} — повторюю")[:300]
            self._progress_item(item)
            return None

    async def _wait_wallet(self, secrets, at_least: Decimal, deadline: float, item) -> Decimal:
        usdc = None
        while True:
            wallet = await self._retry(self._wallet(secrets), item, "гаманець")
            if wallet is not None:
                usdc = wallet[0]
                if usdc >= at_least:
                    return usdc
                item.detail = f"чекаю надходження на гаманець: є ${usdc}, очікую ≥ ${at_least}"
                self._progress_item(item)
            if time.time() > deadline:
                raise ExchangeError(f"кошти не дійшли на гаманець за відведений час (є ${usdc})")
            await asyncio.sleep(self.poll)

    def _progress_item(self, item: RebalanceItem) -> None:
        for job in self.jobs.values():
            if item in job.items:
                self._progress(job)

    # MARK: Collect: Omni -> wallet -> exchange

    async def _collect(self, job: RebalanceJob, item: RebalanceItem) -> None:
        self._require_stopped(item.account_id)
        cex, cex_addr, _ = self._addresses()[item.account_id]
        if not cex or not cex_addr:
            raise StoreError("немає адреси біржі")
        secrets = self.store.account_secrets(item.account_id)
        self.bus.add_secret(secrets.proxy)
        amount = Decimal(item.amount)

        info = await asyncio.wait_for(self.gateway.withdrawal_info(secrets), timeout=120)
        if info.unavailable:
            raise StoreError(f"виведення з Omni недоступне: {info.unavailable}")
        # the engine refuses more than min(max withdrawable, balance - fee) ("safe amount");
        # "withdraw all" asks for the whole balance, so clamp to that limit
        available = Decimal(str(info.available))
        fee = Decimal(str(getattr(info, "fee", 0) or 0))
        balance = Decimal(str(getattr(info, "balance", available)))
        limit = _cents(min(max(available, Decimal(0)), max(balance - fee, Decimal(0))))
        if limit < amount:
            amount = limit
            if amount <= 0:
                raise StoreError("в Omni немає доступних коштів для виведення")
        before, eth = await self._wallet(secrets)
        # gas first: without it the money would get stuck in the wallet halfway
        if eth is not None and eth < MIN_GAS_ETH:
            raise StoreError(f"мало ETH на газ ({eth}): докиньте трохи ETH в Arbitrum і повторіть")

        item.detail = f"виведення ${amount} з Omni на гаманець (до 30 хв)"
        self._progress(job)
        transfer_id = await self.gateway.withdraw(secrets, amount)
        item.funds_at = "гаманець account (Arbitrum) або в дорозі з Omni"
        fee = Decimal(str(getattr(info, "fee", 0) or 0))
        after = await self._wait_wallet(
            secrets, before + amount - fee - CENT, time.time() + self.wallet_wait, item
        )
        received = _cents(after - before)
        item.funds_at = "гаманець account (Arbitrum)"

        _, eth = await self._wallet(secrets)
        if eth is not None and eth < MIN_GAS_ETH:
            raise StoreError(f"мало ETH на газ ({eth}): докиньте трохи ETH в Arbitrum і повторіть")
        item.detail = f"переказ ${received} USDC на {cex} {cex_addr[:8]}…"
        self._progress(job)
        await self.gateway.wallet_send_usdc(secrets, cex_addr, received)
        item.funds_at = None
        item.amount = str(received)
        item.detail = f"collected ${received} → {cex} (Omni transfer {transfer_id})"

    # MARK: Distribute: exchange -> wallet -> Omni

    async def _distribute(self, job: RebalanceJob, item: RebalanceItem) -> None:
        # a top-up is an Omni deposit like the Deposit button: the group may keep trading
        # (only taking money out of Omni needs it stopped and flat)
        _, _, wallet = self._addresses()[item.account_id]
        secrets = self.store.account_secrets(item.account_id)
        self.bus.add_secret(secrets.proxy)
        amount = Decimal(item.amount)

        ex, net, amount = await self._pick_exchange(item, amount, job.source)
        if amount < net.minimum:
            raise StoreError(
                f"сума ${amount} менша за мінімум виведення {ex.name} (${net.minimum})"
            )
        before, _ = await self._wallet(secrets)
        item.detail = f"{ex.name}: виведення ${amount} на гаманець {wallet[:8]}…"
        self._progress(job)
        withdrawal_id = await ex.withdraw_usdc(wallet, amount)
        item.funds_at = f"{ex.name} (виведення {withdrawal_id} в обробці)"

        deadline = time.time() + self.exchange_wait
        while True:
            status = await self._retry(ex.withdrawal_status(withdrawal_id), item, ex.name)
            if status == "failed":
                raise ExchangeError(f"{ex.name} відхилила виведення {withdrawal_id}")
            wallet = await self._retry(self._wallet(secrets), item, "гаманець")
            usdc = None if wallet is None else wallet[0]
            # exchanges deduct the fee either from the amount or on top: accept both
            if usdc is not None and usdc >= before + amount - net.fee - CENT:
                break
            if time.time() > deadline:
                raise ExchangeError(
                    f"виведення {withdrawal_id} не дійшло за відведений час ({status})"
                )
            if status is not None and usdc is not None:
                item.detail = f"{ex.name}: виведення {withdrawal_id} — {status}, на гаманці ${usdc}"
                self._progress(job)
            await asyncio.sleep(self.poll)
        received = _cents(usdc - before)
        item.funds_at = "гаманець account (Arbitrum)"

        item.detail = f"депозит ${received} в Omni (до 30 хв)"
        self._progress(job)
        transfer_id = await self.gateway.deposit(secrets, received)
        item.funds_at = None
        item.amount = str(received)
        item.exchange = ex.name
        item.detail = f"distributed ${received} from {ex.name} (Omni transfer {transfer_id})"

    async def _pick_exchange(self, item: RebalanceItem, amount: Decimal, only: str | None = None):
        """(exchange, network, amount): the cheapest exchange (withdrawal fee) that covers the
        amount plus fee; if none does, the richest pays what it has minus the fee. `only`: the
        operator chose the exchange."""
        errors, usable, candidates = [], [], []
        for name in [only] if only else API_EXCHANGES:
            try:
                ex = self.exchange_factory(name)
                bal, net = await asyncio.gather(ex.usdc_balance(), ex.usdc_network())
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            if not net.withdraw_enabled:
                errors.append(f"{name}: виведення USDC Arbitrum вимкнено біржею")
                continue
            candidates.append((net.fee, bal, ex, net))
        for _, bal, ex, net in sorted(candidates, key=lambda c: c[0]):
            if bal >= amount + net.fee:
                return ex, net, amount
            errors.append(f"{ex.name}: ${bal} < ${amount} + комісія ${net.fee}")
            usable.append((bal, ex, net))
        for bal, ex, net in sorted(usable, key=lambda u: -u[0]):
            partial = _cents(bal - net.fee)
            if partial >= max(net.minimum, Decimal(1)):
                return ex, net, partial
        raise StoreError("немає біржі з достатнім балансом: " + "; ".join(errors))

    # MARK: Gas: exchange -> wallets (native ETH on Arbitrum)

    def control(self, job_id: str, action: str, *, author: str) -> RebalanceJob:
        job = self.jobs.get(job_id)
        if job is None or job.status not in ("running", "queued"):
            raise StoreError("Черга вже не виконується", status=409)
        if action == "pause":
            job.paused = True
        elif action == "resume":
            job.paused = False
        elif action == "cancel":
            job.cancelled = True
        else:
            raise StoreError("Дія: pause, resume або cancel")
        what = {"pause": "paused", "resume": "resumed", "cancel": "cancelled"}[action]
        self.bus.emit("rebalance", f"REBALANCE queue {what} by {author}", level="warning")
        self._progress(job)
        return job

    async def wallets_eth(self) -> dict[int, Decimal | None]:
        """ETH of every account's wallet on Arbitrum (public RPC, read-only)."""
        from lib.evm import ARBITRUM, create_rpc

        rpc = create_rpc(ARBITRUM)
        out: dict[int, Decimal | None] = {}
        for acc_id, (_, _, address) in self._addresses().items():
            try:
                wei = int(await rpc.call("eth_getBalance", address, "latest"), 16)
                out[acc_id] = Decimal(wei) / Decimal(10**18)
            except Exception:
                out[acc_id] = None
            await asyncio.sleep(0.1)
        return out

    async def gas_overview(self) -> dict[str, Any]:
        eth = await self.wallets_eth()
        names = {a["id"]: (a["name"], a.get("group_name")) for a in self.store.list_accounts()}
        exchanges: dict[str, Any] = {}
        for name in API_EXCHANGES:
            try:
                ex = self.exchange_factory(name)
                bal, net = await asyncio.gather(ex.eth_balance(), ex.eth_network())
                exchanges[name] = {
                    "ok": True,
                    "eth": str(bal),
                    "fee": str(net.fee),
                    "minimum": str(net.minimum),
                    "withdraw_enabled": net.withdraw_enabled,
                }
            except Exception as e:
                exchanges[name] = {"ok": False, "error": self.bus.clean(f"{e}")[:300]}
        rows = sorted(eth.items(), key=lambda x: (x[1] is not None, x[1] or 0))
        return {
            "low": str(LOW_GAS_ETH),
            "accounts": [
                {
                    "account_id": i,
                    "name": names[i][0],
                    "group": names[i][1],
                    "eth": None if v is None else str(v),
                }
                for i, v in rows
                if i in names
            ],
            "exchanges": exchanges,
        }

    async def start_gas(
        self, account_ids: list[int], amount: Decimal, *, author: str
    ) -> RebalanceJob:
        if self.busy:
            raise StoreError("Ребаланс уже виконується", status=409)
        if not account_ids:
            raise StoreError("Виберіть accounts")
        if amount <= 0 or amount > MAX_GAS_ETH:
            raise StoreError(f"ETH на гаманець: від 0 до {MAX_GAS_ETH}")
        names = {a["id"]: a["name"] for a in self.store.list_accounts()}
        unknown = [i for i in account_ids if i not in names]
        if unknown:
            raise StoreError(f"Невідомі accounts: {unknown}")
        job = RebalanceJob(
            id=uuid.uuid4().hex[:12],
            kind="rebalance_gas",
            items=[
                RebalanceItem(i, names[i], str(amount), None) for i in dict.fromkeys(account_ids)
            ],
        )
        self.jobs[job.id] = job
        asyncio.create_task(self._run(job, self._gas, author), name=f"rebalance-{job.id}")
        return job

    async def _pick_eth_exchange(self, amount: Decimal):
        """(exchange, network, amount): the exchange with the smallest minimum withdrawal (the
        amount is raised to it), then the lower fee, that has the ETH for it."""
        errors, candidates = [], []
        for name in API_EXCHANGES:
            try:
                ex = self.exchange_factory(name)
                bal, net = await asyncio.gather(ex.eth_balance(), ex.eth_network())
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            if not net.withdraw_enabled:
                errors.append(f"{name}: виведення ETH Arbitrum вимкнено біржею")
                continue
            candidates.append((net.minimum, net.fee, bal, ex, net))
        for minimum, fee, bal, ex, net in sorted(candidates, key=lambda c: (c[0], c[1])):
            send = max(amount, minimum)
            if send > MAX_GAS_ETH:
                errors.append(f"{ex.name}: мінімум виведення {minimum} ETH")
                continue
            if bal >= send + fee:
                return ex, net, send
            errors.append(f"{ex.name}: {bal} ETH < {send} + комісія {fee}")
        raise StoreError("немає біржі з достатнім ETH: " + "; ".join(errors))

    async def _gas(self, job: RebalanceJob, item: RebalanceItem) -> None:
        _, _, wallet = self._addresses()[item.account_id]
        secrets = self.store.account_secrets(item.account_id)
        self.bus.add_secret(secrets.proxy)
        ex, net, amount = await self._pick_eth_exchange(Decimal(item.amount))
        _, before = await self._wallet(secrets)
        before = before or Decimal(0)
        item.detail = f"{ex.name}: виведення {amount} ETH на гаманець {wallet[:8]}…"
        self._progress(job)
        withdrawal_id = await ex.withdraw_eth(wallet, amount)
        item.funds_at = f"{ex.name} (виведення ETH {withdrawal_id} в обробці)"
        deadline = time.time() + self.exchange_wait
        while True:
            status = await self._retry(ex.withdrawal_status(withdrawal_id, "ETH"), item, ex.name)
            if status == "failed":
                raise ExchangeError(f"{ex.name} відхилила виведення {withdrawal_id}")
            wallet = await self._retry(self._wallet(secrets), item, "гаманець")
            eth = None if wallet is None else wallet[1] or Decimal(0)
            # the fee may come out of the amount or on top: accept both
            if eth is not None and eth >= before + amount - net.fee - Decimal("0.000001"):
                break
            if time.time() > deadline:
                raise ExchangeError(
                    f"виведення {withdrawal_id} не дійшло за відведений час ({status})"
                )
            if status is not None and eth is not None:
                item.detail = (
                    f"{ex.name}: виведення {withdrawal_id} — {status}, на гаманці {eth} ETH"
                )
                self._progress(job)
            await asyncio.sleep(self.poll)
        item.funds_at = None
        item.amount = str(eth - before)
        item.exchange = ex.name
        item.detail = f"gas {eth - before} ETH from {ex.name}, wallet now {eth} ETH"

    # MARK: Transfer: exchange -> exchange

    async def transfer_preview(
        self, src: str, dst: str, network: str = "arbitrum"
    ) -> dict[str, Any]:
        if src == dst or src not in API_EXCHANGES or dst not in API_EXCHANGES:
            raise StoreError("Біржі: дві різні з " + ", ".join(API_EXCHANGES))
        if network not in NETWORKS:
            raise StoreError("Мережа: arbitrum або bsc")
        s_ex, d_ex = self.exchange_factory(src), self.exchange_factory(dst)
        bal, net, addrs, dst_bal, d_net = await asyncio.gather(
            s_ex.usdc_balance(),
            s_ex.usdc_network(network),
            d_ex.deposit_addresses(network),
            d_ex.usdc_balance(),
            d_ex.usdc_network(network),  # the destination must list the same USDC contract
        )
        return {
            "src": src,
            "dst": dst,
            "network_kind": network,
            "dst_network": d_net.name,
            "src_usdc": str(bal),
            "dst_usdc": str(dst_bal),
            "network": net.name,
            "fee": str(net.fee),
            "minimum": str(net.minimum),
            "withdraw_enabled": net.withdraw_enabled,
            "max": str(max(_cents(min(bal - net.fee, MAX_TRANSFER)), Decimal(0))),
            "addresses": addrs,
        }

    async def start_transfer(
        self,
        src: str,
        dst: str,
        address: str,
        amount: Decimal | None,
        *,
        author: str,
        network: str = "arbitrum",
    ) -> RebalanceJob:
        if self.busy:
            raise StoreError("Ребаланс уже виконується", status=409)
        p = await self.transfer_preview(src, dst, network)
        # only an address the destination exchange itself reports for USDC on this network
        if address.lower() not in {a.lower() for a in p["addresses"]}:
            raise StoreError(f"Адреса не є депозитною адресою {dst} для USDC ({network})")
        if not p["withdraw_enabled"]:
            raise StoreError(f"{src}: виведення USDC Arbitrum вимкнено біржею")
        top = Decimal(p["max"])
        amount = top if amount is None else min(_cents(amount), top)
        if amount < max(Decimal(p["minimum"]), Decimal(1)):
            raise StoreError(f"Сума ${amount} менша за мінімум {src} (${p['minimum']})")
        job = RebalanceJob(
            id=uuid.uuid4().hex[:12],
            kind="rebalance_transfer",
            items=[
                RebalanceItem(0, f"{src} → {dst} · {network}", str(amount), dst, detail=address)
            ],
        )
        self.jobs[job.id] = job
        asyncio.create_task(self._run(job, self._transfer, author), name=f"rebalance-{job.id}")
        return job

    async def _transfer(self, job: RebalanceJob, item: RebalanceItem) -> None:
        route, network = item.name.split(" · ")
        src, dst = route.split(" → ")
        address = str(item.detail)
        s_ex, d_ex = self.exchange_factory(src), self.exchange_factory(dst)
        amount = Decimal(item.amount)
        bal, net = await asyncio.gather(s_ex.usdc_balance(), s_ex.usdc_network(network))
        if bal < amount + net.fee:
            amount = _cents(bal - net.fee)
            if amount < net.minimum:
                raise StoreError(f"{src}: недостатньо USDC (${bal})")
        before = await d_ex.usdc_balance()
        item.detail = f"{src}: виведення ${amount} на {dst} {address[:8]}…"
        self._progress(job)
        withdrawal_id = await s_ex.withdraw_usdc(address, amount, network)
        item.funds_at = f"{src} (виведення {withdrawal_id} в обробці) або в дорозі на {dst}"
        deadline = time.time() + self.exchange_wait
        while True:
            status = await self._retry(s_ex.withdrawal_status(withdrawal_id), item, src)
            if status == "failed":
                raise ExchangeError(f"{src} відхилила виведення {withdrawal_id}")
            now = await self._retry(d_ex.usdc_balance(), item, dst)
            if now is not None and now >= before + amount - net.fee - CENT:
                break
            if time.time() > deadline:
                raise ExchangeError(
                    f"переказ {withdrawal_id} не зарахувався на {dst} за відведений час ({status})"
                )
            if status is not None and now is not None:
                item.detail = f"{src}: {withdrawal_id} — {status}; на {dst} ${now}"
                self._progress(job)
            await asyncio.sleep(self.poll)
        item.funds_at = None
        item.amount = str(_cents(now - before))
        item.detail = f"transferred ${item.amount} {src} → {dst} ({withdrawal_id})"
