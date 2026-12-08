# Operator-initiated deposits (wallet USDC on Arbitrum → Omni), built on the engine's own
# OmniClient.deposit_balances() / OmniClient.deposit(). Withdrawals are intentionally not offered.
#
# Safety rules:
# - one deposit job at a time, accounts processed sequentially, 20–60 s apart (like the rebalance);
# - a failed or unconfirmed deposit stops the job: its final state is unknown, so nothing is retried
#   automatically (a retry could double-send);
# - every amount is re-checked against the wallet balance right before sending.
import asyncio
import random
import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from .events import EventBus
from .monitor import Monitor
from .omni import OmniGateway
from .store import Store, StoreError

MIN_DEPOSIT = Decimal(10)  # engine default deposit_min_amount
MAX_DEPOSIT = Decimal(100_000)  # sanity cap per account per job
SPACING_SEC = (20, 60)  # was the engine default 2-4 min: 58 accounts took ~3 h
CENT = Decimal("0.01")


def parse_usd(value: Any, field_name: str) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(CENT, rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        raise StoreError("Невалідна сума", field=field_name) from None
    if not amount.is_finite() or amount <= 0:
        raise StoreError("Сума має бути більшою за 0", field=field_name)
    return amount


def plan_amount(
    mode: str, value: Decimal, exchange: Decimal, wallet: Decimal
) -> tuple[Decimal, str]:
    """(amount, status). Mirrors engine semantics: never more than the wallet holds."""
    if mode == "amount":
        wanted = value
    else:  # top up to target
        if exchange >= value:
            return Decimal(0), "баланс уже ≥ цілі"
        wanted = value - exchange
    amount = min(wanted, wallet).quantize(CENT, rounding=ROUND_DOWN)
    if amount < MIN_DEPOSIT:
        if wallet < MIN_DEPOSIT:
            return Decimal(0), f"на гаманці менше ${MIN_DEPOSIT}"
        return Decimal(0), f"сума менша за мінімум ${MIN_DEPOSIT}"
    if amount > MAX_DEPOSIT:
        return Decimal(0), f"більше ліміту ${MAX_DEPOSIT:,} на account"
    if amount < wanted:
        return amount, "частково: на гаманці менше, ніж потрібно"
    return amount, "deposit"


@dataclass
class DepositItem:
    account_id: int
    name: str
    amount: str
    state: str = "pending"  # pending | waiting | depositing | ok | failed | skipped
    detail: str | None = None


@dataclass
class DepositJob:
    id: str
    kind: str = "deposit"
    status: str = "running"  # running | done | failed
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    items: list[DepositItem] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = sum(1 for i in self.items if i.state == "ok")
        data["failed"] = sum(1 for i in self.items if i.state == "failed")
        return data


class Deposits:
    def __init__(self, store: Store, gateway: OmniGateway, monitor: Monitor, bus: EventBus):
        self.store = store
        self.gateway = gateway
        self.monitor = monitor
        self.bus = bus
        self.jobs: dict[str, DepositJob] = {}
        self._lock = asyncio.Lock()
        self.spacing = SPACING_SEC

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    async def preview(self, account_ids: list[int], mode: str, value: Any) -> dict[str, Any]:
        if mode not in ("amount", "target"):
            raise StoreError("mode: amount або target")
        target = parse_usd(value, "value")
        rows = []
        for acc in [a for a in self.store.list_accounts() if a["id"] in set(account_ids)]:
            row: dict[str, Any] = {"id": acc["id"], "name": acc["name"]}
            try:
                secrets = self.store.account_secrets(acc["id"])
                self.bus.add_secret(secrets.proxy)
                b = await asyncio.wait_for(self.gateway.deposit_balances(secrets), timeout=120)
                row.update(
                    exchange=str(b.exchange),
                    wallet=str(b.wallet),
                    native=None if b.native is None else str(b.native),
                )
                if b.unavailable:
                    row.update(amount="0", status=b.unavailable, problem=True)
                else:
                    amount, status = plan_amount(mode, target, b.exchange, b.wallet)
                    row.update(amount=str(amount), status=status, problem=amount == 0)
            except Exception as e:
                row.update(
                    amount="0",
                    status=self.bus.clean(f"{type(e).__name__}: {e}")[:200],
                    problem=True,
                )
            rows.append(row)
        planned = [r for r in rows if Decimal(r["amount"]) > 0]
        return {
            "mode": mode,
            "value": str(target),
            "rows": rows,
            "total": str(sum((Decimal(r["amount"]) for r in planned), Decimal(0))),
            "count": len(planned),
            "spacing_sec": list(self.spacing),
            "busy": self.busy,
        }

    def start(self, account_ids: list[int], mode: str, value: Any, *, author: str) -> DepositJob:
        if self.busy:
            raise StoreError("Інший депозит уже виконується", status=409)
        if mode not in ("amount", "target"):
            raise StoreError("mode: amount або target")
        target = parse_usd(value, "value")
        accounts = [a for a in self.store.list_accounts() if a["id"] in set(account_ids)]
        if not accounts:
            raise StoreError("Не обрано жодного account")
        job = DepositJob(
            id=uuid.uuid4().hex[:12], items=[DepositItem(a["id"], a["name"], "0") for a in accounts]
        )
        self.jobs[job.id] = job
        asyncio.create_task(self._run(job, mode, target, author), name=f"deposit-{job.id}")
        return job

    async def _run(self, job: DepositJob, mode: str, target: Decimal, author: str) -> None:
        async with self._lock:
            self.bus.emit(
                "deposit",
                f"DEPOSIT started by {author}: {len(job.items)} account(s), "
                f"{'amount' if mode == 'amount' else 'top up to'} ${target}",
                level="warning",
            )
            sent = 0
            try:
                for item in job.items:
                    if job.status != "running":
                        item.state, item.detail = (
                            "skipped",
                            "черга зупинена через попередню помилку",
                        )
                        continue
                    # Re-read balances right before sending: never trust the preview.
                    secrets = self.store.account_secrets(item.account_id)
                    self.bus.add_secret(secrets.proxy)
                    try:
                        b = await asyncio.wait_for(
                            self.gateway.deposit_balances(secrets), timeout=120
                        )
                    except Exception as e:
                        item.state = "skipped"
                        item.detail = self.bus.clean(f"баланс не прочитано: {e}")[:200]
                        self._progress(job)
                        continue
                    amount, status = (
                        (Decimal(0), b.unavailable)
                        if b.unavailable
                        else plan_amount(mode, target, b.exchange, b.wallet)
                    )
                    if amount <= 0:
                        item.state, item.detail = "skipped", status
                        self._progress(job)
                        continue
                    if sent:
                        wait = random.randint(*self.spacing)
                        item.state, item.detail = (
                            "waiting",
                            f"пауза {wait // 60} хв {wait % 60} с перед депозитом",
                        )
                        self._progress(job)
                        await asyncio.sleep(wait)
                    item.amount = str(amount)
                    item.state, item.detail = (
                        "depositing",
                        "permit → transfer → очікування підтвердження (до 30 хв)",
                    )
                    self._progress(job)
                    try:
                        transfer_id = await self.gateway.deposit(secrets, amount)
                    except Exception as e:
                        item.state = "failed"
                        item.detail = (
                            self.bus.clean(f"{type(e).__name__}: {e}")[:300]
                            + " · стан невідомий: перевірте баланс в Omni перед повтором"
                        )
                        job.status = "failed"
                        self.bus.emit(
                            "deposit",
                            f"Deposit ${amount} FAILED: {item.detail}",
                            account=item.name,
                            level="error",
                        )
                        self._progress(job)
                        continue
                    sent += 1
                    item.state, item.detail = "ok", f"зараховано, transfer {transfer_id}"
                    self.bus.emit(
                        "deposit",
                        f"Deposit ${amount} confirmed (transfer {transfer_id})",
                        account=item.name,
                        level="success",
                    )
                    self._progress(job)
                    try:
                        await self.monitor.sync_account(item.account_id, with_profile=False)
                    except Exception:
                        pass
                if job.status == "running":
                    job.status = "done"
            except Exception as e:
                job.status = "failed"
                self.bus.emit("deposit", f"DEPOSIT aborted: {e}", level="error")
            finally:
                job.finished_at = time.time()
                self._progress(job)
                ok = sum(1 for i in job.items if i.state == "ok")
                self.bus.emit(
                    "deposit",
                    f"DEPOSIT finished: {ok}/{len(job.items)} confirmed",
                    level="success" if job.status == "done" else "error",
                )
                self.bus.notify("accounts")

    def _progress(self, job: DepositJob) -> None:
        self.bus.broadcast("job", job.as_json())
