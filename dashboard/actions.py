# CLOSE / CLOSE ALL with progress and verification.
# Closing uses the engine's own strategy.execution.close_all; success is only reported after
# re-reading positions and pending orders from Omni and finding none.
import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from .events import EventBus
from .monitor import Monitor
from .omni import OmniGateway
from .process_manager import ProcessManager
from .store import Store, StoreError

VERIFY_ATTEMPTS = 3
VERIFY_DELAY = 3.0


@dataclass
class JobItem:
    account_id: int
    name: str
    state: str = "pending"  # pending | stopping | closing | verifying | ok | failed
    detail: str | None = None


@dataclass
class Job:
    id: str
    kind: str
    status: str = "running"  # running | done | failed
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    stopped_groups: list[str] = field(default_factory=list)
    items: list[JobItem] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = sum(1 for i in self.items if i.state == "ok")
        data["failed"] = sum(1 for i in self.items if i.state == "failed")
        return data


class Actions:
    def __init__(
        self,
        store: Store,
        pm: ProcessManager,
        gateway: OmniGateway,
        monitor: Monitor,
        bus: EventBus,
    ):
        self.store = store
        self.pm = pm
        self.gateway = gateway
        self.monitor = monitor
        self.bus = bus
        self.jobs: dict[str, Job] = {}
        self._close_lock = asyncio.Lock()

    def preview(self, account_ids: list[int]) -> dict[str, Any]:
        accounts = [a for a in self.store.list_accounts() if a["id"] in set(account_ids)]
        groups = {a["group_id"]: a["group_name"] for a in accounts if a["group_id"]}
        running = [
            {"id": gid, "name": name}
            for gid, name in groups.items()
            if gid is not None and self.pm.is_active(gid)
        ]
        affected_members = {
            m["name"]
            for g in self.store.list_groups()
            if g["id"] in {r["id"] for r in running}
            for m in g["accounts"]
        }
        version = self.store.current_version()
        return {
            "accounts": [
                {
                    "id": a["id"],
                    "name": a["name"],
                    "balance": a["balance"],
                    "positions": len(a["positions"]),
                    "group": a["group_name"],
                    "last_sync": a["last_sync"],
                }
                for a in accounts
            ],
            "open_positions": sum(len(a["positions"]) for a in accounts),
            "total_balance": str(sum(float(a["balance"] or 0) for a in accounts)),
            "running_groups": running,
            "also_stopped_accounts": sorted(affected_members - {a["name"] for a in accounts}),
            "strategy": version["profiles"][version["default"]],
            "profiles": sorted(
                {
                    g["profile"]
                    for g in self.store.list_groups()
                    if g["id"] in {a["group_id"] for a in accounts}
                }
            ),
            "strategy_version": version["id"],
        }

    def start_close(self, account_ids: list[int], *, kind: str) -> Job:
        if self._close_lock.locked():
            raise StoreError("Інша операція CLOSE вже виконується", status=409)
        accounts = [a for a in self.store.list_accounts() if a["id"] in set(account_ids)]
        if not accounts:
            raise StoreError("Не обрано жодного account")
        job = Job(
            id=uuid.uuid4().hex[:12],
            kind=kind,
            items=[JobItem(a["id"], a["name"]) for a in accounts],
        )
        self.jobs[job.id] = job
        asyncio.create_task(self._run_close(job, accounts), name=f"close-{job.id}")
        return job

    async def _run_close(self, job: Job, accounts: list[dict[str, Any]]) -> None:
        async with self._close_lock:
            group_ids = sorted({a["group_id"] for a in accounts if a["group_id"]})
            self.pm.blocked.update(group_ids)
            level = "warning"
            self.bus.emit(
                "emergency_close" if job.kind == "close_all" else "close",
                f"{job.kind.upper()} started for {len(accounts)} account(s)",
                level=level,
            )
            try:
                running = [g for g in group_ids if self.pm.is_active(g)]
                if running:
                    for item in job.items:
                        item.state = "stopping"
                    self._progress(job)
                    names = {g["id"]: g["name"] for g in self.store.list_groups()}
                    job.stopped_groups = [names.get(g, str(g)) for g in running]
                    await self.pm.stop_many(
                        running, reason=job.kind
                    )  # engine closes its own positions

                sem = asyncio.Semaphore(5)

                async def one(item: JobItem) -> None:
                    async with sem:
                        await self._close_one(job, item)

                await asyncio.gather(*(one(i) for i in job.items))
                job.status = "done" if all(i.state == "ok" for i in job.items) else "failed"
            except Exception as e:
                job.status = "failed"
                self.bus.emit("close", f"{job.kind} aborted: {e}", level="error")
            finally:
                self.pm.blocked.difference_update(group_ids)
                job.finished_at = time.time()
                self._progress(job)
                ok = sum(1 for i in job.items if i.state == "ok")
                self.bus.emit(
                    "emergency_close" if job.kind == "close_all" else "close",
                    f"{job.kind.upper()} finished: {ok}/{len(job.items)} verified flat",
                    level="success" if job.status == "done" else "error",
                )

    async def _close_one(self, job: Job, item: JobItem) -> None:
        try:
            secrets = self.store.account_secrets(item.account_id)
            self.bus.add_secret(secrets.proxy)
            item.state = "closing"
            self._progress(job)
            await self.gateway.close_all(secrets)
            item.state = "verifying"
            self._progress(job)
            state = None
            for attempt in range(VERIFY_ATTEMPTS):
                state = await self.gateway.open_state(secrets)
                if state.flat:
                    break
                if attempt < VERIFY_ATTEMPTS - 1:
                    await asyncio.sleep(VERIFY_DELAY)
                    await self.gateway.close_all(secrets)
            assert state is not None
            if state.flat:
                item.state, item.detail = "ok", "0 positions, 0 pending orders"
            else:
                item.state = "failed"
                item.detail = (
                    f"still open: {state.positions} positions, {state.pending_orders} orders"
                )
        except Exception as e:
            item.state = "failed"
            item.detail = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
        finally:
            self.bus.emit(
                "close",
                f"{item.state}: {item.detail or ''}",
                account=item.name,
                level="success" if item.state == "ok" else "error",
            )
            self._progress(job)
            try:
                await self.monitor.sync_account(item.account_id, with_profile=False)
            except Exception:
                pass

    def _progress(self, job: Job) -> None:
        self.bus.broadcast("job", job.as_json())
