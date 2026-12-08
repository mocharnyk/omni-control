# Worker lifecycle: one OS process per group running the unmodified engine command
#   python -m apps.omni -c runtime/workers/<group>.toml trade
# Stop = one SIGINT (engine cancels, runs close_all, exits). Never a second signal before timeout.
#
# Workers outlive a dashboard restart (settings.keep_workers, on by default on Linux): they write
# straight into data/logs/<group>.log (no pipe to the dashboard that would break) and are started
# with subprocess.Popen (asyncio kills its subprocesses when its transports close). On start the
# dashboard adopts the live workers it finds by pid file + /proc cmdline and follows their logs.
import asyncio
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.utils import parse_duration

from .events import EventBus
from .log_parser import parse_line, should_persist
from .settings import Settings
from .store import ACTIVE_WORKER_STATES, Store, StoreError

IS_POSIX = sys.platform != "win32"
TAIL_LINES = 400
LOG_FILE_MAX = 10 * 1024 * 1024
LOG_FILE_KEEP = 3
# "Update after the cycle": groups to start again after the dashboard restarted itself
RESUME_KEY = "resume_after_update"
RESUME_MAX_AGE = 3600
# start / stop queues (and planned starts after "apply settings") that a restart interrupted
QUEUES_KEY = "resume_queues"
UPDATE_EXIT_CODE = 75  # non-zero on purpose: systemd Restart=on-failure brings the service back


class WorkerError(StoreError):
    pass


class ChildProc:
    """A worker this dashboard started (Popen: not killed when the dashboard exits)."""

    adopted = False

    def __init__(self, popen: subprocess.Popen):
        self.popen = popen
        self.pid = popen.pid

    @property
    def returncode(self) -> int | None:
        return self.popen.poll()

    async def wait(self) -> int:
        while (code := self.popen.poll()) is None:
            await asyncio.sleep(0.5)
        return code

    def send_signal(self, sig: int) -> None:
        self.popen.send_signal(sig)

    def terminate(self) -> None:
        self.popen.terminate()

    def kill(self) -> None:
        self.popen.kill()


class AdoptedProc:
    """A worker started by a previous dashboard run: not our child, exit code unknown."""

    adopted = True

    def __init__(self, pid: int):
        self.pid = pid
        self._code: int | None = None

    @property
    def returncode(self) -> int | None:
        if self._code is None and not _pid_alive(self.pid):
            self._code = -1
        return self._code

    async def wait(self) -> int:
        while self.returncode is None:
            await asyncio.sleep(1)
        return -1

    def send_signal(self, sig: int) -> None:
        os.kill(self.pid, sig)

    def terminate(self) -> None:
        os.kill(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        os.kill(self.pid, getattr(signal, "SIGKILL", signal.SIGTERM))


@dataclass
class WorkerProc:
    group_id: int
    name: str
    proc: ChildProc | AdoptedProc
    started_at: float
    accounts: set[str]
    stop_requested: bool = False
    killed: bool = False
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=TAIL_LINES))
    reader: asyncio.Task | None = None
    waiter: asyncio.Task | None = None
    exited: asyncio.Event = field(default_factory=asyncio.Event)
    gone: bool = False  # process ended: the log reader drains the file and stops


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if not IS_POSIX:
        return False  # dev-only platform; no orphan adoption
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
        return b"apps.omni" in cmdline or b"fake_worker" in cmdline
    except OSError:
        return True


def _cmdline(pid: int) -> str:
    try:
        return (
            Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        )
    except OSError:
        return ""


class ProcessManager:
    def __init__(self, settings: Settings, store: Store, bus: EventBus):
        self.settings = settings
        self.store = store
        self.bus = bus
        self.db = store.db
        self._procs: dict[int, WorkerProc] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._restart_tasks: dict[int, asyncio.Task] = {}
        self._crashes: dict[int, deque[float]] = {}
        self._tails: dict[int, deque[str]] = {}
        self.blocked: set[int] = set()  # groups with a CLOSE in progress
        self.queued: dict[int, float] = {}  # group_id -> planned start time (start queue)
        self._queue_task: asyncio.Task | None = None
        self.stop_queued: dict[int, float] = {}  # group_id -> planned stop time (stop queue)
        self._stop_queue_task: asyncio.Task | None = None
        # update after the cycle: group_id -> {"mode": "restart"|"update", "since": ts}
        self.draining: dict[int, dict[str, Any]] = {}
        self.update_plan: dict[str, Any] | None = None  # mode "update": groups to resume
        # mode "regroup": once every group of the scope finished its trade, regroup_hook(params,
        # scope) re-forms the groups (returns the new group ids) and they start one by one
        self.regroup_plan: dict[str, Any] | None = None
        self.regroup_hook: Callable[[dict[str, Any], list[int] | None], list[int]] | None = None
        # mode "withdraw": once the groups finished, await withdraw_hook(params, group_ids) (moves
        # the money, optionally regroups) and start the group ids it returns
        self.withdraw_hook: Callable[[dict[str, Any], list[int]], Awaitable[list[int]]] | None = (
            None
        )
        self._after_task: asyncio.Task | None = None
        self.regroup_retry_sec = 30.0
        self.regroup_max_wait = 15 * 60  # positions still shown open after the exit: wait so long
        self.exit_code = 0  # process exit code after shutdown (UPDATE_EXIT_CODE = restart me)
        self.request_shutdown = lambda: os.kill(os.getpid(), signal.SIGTERM)
        self._after_drain: dict[int, asyncio.Task] = {}
        self.restart_at: dict[int, float] = {}  # group_id -> planned start after the drain
        # SIGUSR1 kills a worker that has not installed its handler yet: wait this long after start
        self.drain_min_age = 20.0
        self.pid_dir = settings.runtime_dir / "pids"
        self.log_dir = settings.data_dir / "logs"
        # "update after the cycle" also waits for money jobs (deposits, rebalance): set by the app
        self.money_busy: Any = lambda: None
        self.money_recheck_sec = 15.0
        self._money_wait_noted = False

    def _lock(self, group_id: int) -> asyncio.Lock:
        return self._locks.setdefault(group_id, asyncio.Lock())

    # MARK: State helpers

    def _set(self, group_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = :{k}" for k in fields)
        self.db.run(f"UPDATE workers SET {cols} WHERE group_id = :gid", {**fields, "gid": group_id})
        self.bus.notify("workers")

    def status(self, group_id: int) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM workers WHERE group_id = ?", (group_id,))
        if not row:
            raise WorkerError("Групу не знайдено", status=404)
        wp = self._procs.get(group_id)
        row["uptime_sec"] = time.time() - wp.started_at if wp else None
        return row

    def is_active(self, group_id: int) -> bool:
        wp = self._procs.get(group_id)
        return bool(wp and wp.proc.returncode is None) or group_id in self._restart_tasks

    def tail(self, group_id: int, limit: int = 200) -> list[str]:
        lines = self._tails.get(group_id) or deque()
        return list(lines)[-limit:]

    # MARK: Recovery on dashboard start

    def recover(self) -> None:
        """Nothing auto-starts. Live workers of the previous run are adopted (keep_workers) or
        marked orphaned; the rest are marked stopped."""
        self.pid_dir.mkdir(parents=True, exist_ok=True)
        for row in self.db.all("SELECT * FROM workers"):
            pid = row["pid"]
            if pid and _pid_alive(pid) and self._adopt(row):
                continue
            if pid and _pid_alive(pid):
                self._set(
                    row["group_id"],
                    status="orphaned",
                    desired="stopped",
                    last_error="Worker process from a previous dashboard run is still alive. "
                    "Stop it before starting again.",
                    last_error_at=time.time(),
                )
                continue
            if row["status"] in ACTIVE_WORKER_STATES:
                self._set(
                    row["group_id"],
                    status="stopped",
                    desired="stopped",
                    pid=None,
                    last_error="Dashboard restarted while this worker was active; "
                    "check positions (Overview shows orphaned positions).",
                    last_error_at=time.time(),
                )
            elif row["status"] != "error":
                self._set(row["group_id"], status="stopped", desired="stopped", pid=None)

    def _adopt(self, row: dict[str, Any]) -> bool:
        """Follow a worker the previous dashboard run left running (only one it started with a
        log file: an old pipe-fed worker loses its output with the old dashboard)."""
        gid, pid = row["group_id"], row["pid"]
        if not self.settings.keep_workers or not IS_POSIX:
            return False
        if self._read_pid(gid) != (pid, "file"):
            return False
        try:
            group = self.store.get_group(gid)
        except StoreError:
            return False
        if str(self.store.worker_path(group["name"])) not in _cmdline(pid):
            return False  # a reused pid or another group's worker
        members = {a["name"] for a in group["accounts"] if a["enabled"]}
        wp = WorkerProc(
            gid, group["name"], AdoptedProc(pid), row["started_at"] or time.time(), members
        )
        wp.tail = self._tails.setdefault(gid, deque(maxlen=TAIL_LINES))
        path = self.log_dir / f"{group['name']}.log"
        offset = path.stat().st_size if path.exists() else 0
        wp.tail.extend(_last_lines(path, 60))  # context for a crash reason, not re-emitted
        self._procs[gid] = wp
        if row["status"] not in ACTIVE_WORKER_STATES:
            self._set(gid, status="running", desired="running")
        self.bus.emit(
            "worker_started",
            f"Worker adopted after the dashboard restart, pid {pid} (kept trading)",
            worker=group["name"],
        )
        wp.reader = asyncio.create_task(self._read_output(wp, offset), name=f"worker-read-{gid}")
        wp.waiter = asyncio.create_task(self._wait_exit(wp), name=f"worker-wait-{gid}")
        return True

    # MARK: Start

    def _command(self, config_path: Path) -> list[str]:
        if self.settings.worker_command:
            return [*self.settings.worker_command, str(config_path)]
        return [sys.executable, "-m", "apps.omni", "-c", str(config_path), "trade"]

    def _env(self, group_name: str | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("DASH_")}
        env.update(
            DF_TELEMETRY="0",
            DF_NO_UPDATE_NOTIFIER="1",
            PYTHONUNBUFFERED="1",
            NO_COLOR="1",
            LOGURU_LEVEL=self.settings.log_level,
        )
        env.pop("DF_LOG_FILE", None)  # the dashboard captures and rotates worker output itself
        env.pop("CAPTCHA_KEY", None)
        # smart symbol choice: workers share "who trades which symbol now" through this dir
        env["DF_SYMBOL_CLAIMS_DIR"] = str(self.settings.runtime_dir / "symbol-claims")
        env["DF_SYMBOL_COSTS_FILE"] = str(self.settings.runtime_dir / "symbol-costs.json")
        env["DF_PRICES_FILE"] = str(self.settings.runtime_dir / "prices.json")  # trend skew
        if group_name:
            env["DF_WORKER_NAME"] = group_name
        captcha = self.store.captcha_key()
        if captcha:
            env["CAPTCHA_KEY"] = captcha  # engine reads it from env (lib/unwaf_cf.py)
        return env

    async def start(self, group_id: int, *, reason: str = "manual") -> dict[str, Any]:
        if self.update_plan and reason not in ("update", "auto-restart"):
            raise WorkerError(
                "Йде оновлення: групи доторговують угоди. Скасуйте оновлення, щоб запустити групу.",
                status=409,
            )
        if reason != "auto-restart":
            self.stop_dequeue(group_id, reason="started again")
        async with self._lock(group_id):
            return await self._start_locked(group_id, reason=reason)

    async def _start_locked(self, group_id: int, *, reason: str) -> dict[str, Any]:
        wp = self._procs.get(group_id)
        if wp and wp.proc.returncode is None:
            return {"group_id": group_id, "result": "already_running", "pid": wp.proc.pid}
        if group_id in self.blocked:
            raise WorkerError("Для цієї групи виконується CLOSE — START заблоковано", status=409)
        row = self.status(group_id)
        if row["status"] == "orphaned" and row["pid"] and _pid_alive(row["pid"]):
            raise WorkerError("Старий worker process ще працює — спочатку STOP", status=409)
        if reason == "manual":
            self._cancel_restart(group_id)
            self._cancel_after_drain(group_id)
            self._crashes.pop(group_id, None)

        group = self.store.get_group(group_id)
        path, _file_hash = self.store.render_worker(group_id)  # validates like the engine
        self._set(group_id, status="starting", desired="running", exit_code=None)
        members = {a["name"] for a in group["accounts"] if a["enabled"]}

        kwargs: dict[str, Any] = {}
        if IS_POSIX:
            kwargs["start_new_session"] = True  # terminal/tty signals never reach workers
        else:
            kwargs["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP (dev only)
        log_path = self.log_dir / f"{group['name']}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # the worker owns its log file: no pipe to break when the dashboard restarts
            with open(log_path, "ab") as log_fp:
                offset = log_fp.tell()
                popen = subprocess.Popen(
                    self._command(path),
                    cwd=str(self.settings.engine_root),
                    env=self._env(group["name"]),
                    stdin=subprocess.DEVNULL,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    **kwargs,
                )
            proc = ChildProc(popen)
        except OSError as e:
            self._set(
                group_id,
                status="error",
                desired="stopped",
                last_error=f"Failed to spawn worker: {e}",
                last_error_at=time.time(),
            )
            raise WorkerError(f"Не вдалося запустити worker: {e}", status=500) from None

        wp = WorkerProc(group_id, group["name"], proc, time.time(), members)
        wp.tail = self._tails.setdefault(group_id, deque(maxlen=TAIL_LINES))
        self._procs[group_id] = wp
        self._write_pid(group_id, proc.pid)
        self._set(
            group_id,
            status="running",
            pid=proc.pid,
            started_at=wp.started_at,
            stopped_at=None,
            config_hash=self.store.group_strategy_hash(group),
            last_error=None,
            last_error_at=None,
        )
        self.bus.emit(
            "worker_started", f"Worker started ({reason}), pid {proc.pid}", worker=group["name"]
        )
        wp.reader = asyncio.create_task(
            self._read_output(wp, offset), name=f"worker-read-{group_id}"
        )
        wp.waiter = asyncio.create_task(self._wait_exit(wp), name=f"worker-wait-{group_id}")
        return {"group_id": group_id, "result": "started", "pid": proc.pid}

    # MARK: Stop

    async def stop(self, group_id: int, *, reason: str = "manual") -> dict[str, Any]:
        self.dequeue(group_id, reason=reason)  # a stopped group must not start later from the queue
        async with self._lock(group_id):
            return await self._stop_locked(group_id, reason=reason)

    async def _stop_locked(self, group_id: int, *, reason: str) -> dict[str, Any]:
        self._cancel_restart(group_id)
        if self._cancel_after_drain(group_id):
            name = next(
                (g["name"] for g in self.store.list_groups() if g["id"] == group_id), str(group_id)
            )
            self.bus.emit("update", "Planned start after the update cancelled (STOP)", worker=name)
        wp = self._procs.get(group_id)
        if not wp or wp.proc.returncode is not None:
            row = self.status(group_id)
            if row["status"] == "orphaned" and row["pid"]:
                return await self._stop_orphan(group_id, row["pid"])
            if row["status"] in ("backoff", "starting", "stopping", "running"):
                self._set(group_id, status="stopped", desired="stopped", pid=None)
            else:
                self._set(group_id, desired="stopped")
            return {"group_id": group_id, "result": "not_running"}

        self._set(group_id, status="stopping", desired="stopped")
        if not wp.stop_requested:
            wp.stop_requested = True
            self.bus.emit(
                "worker_stopped",
                f"Stop requested ({reason}); engine is closing positions",
                worker=wp.name,
            )
            self._signal_stop(wp.proc)
        try:
            await asyncio.wait_for(wp.exited.wait(), timeout=self.settings.stop_timeout_sec)
        except TimeoutError:
            wp.killed = True
            self.bus.emit(
                "worker_crashed",
                f"Worker did not exit within {self.settings.stop_timeout_sec}s after SIGINT; killed. "
                "Positions may be open — verify and CLOSE.",
                level="error",
                worker=wp.name,
            )
            try:
                wp.proc.kill()
            except ProcessLookupError:
                pass
            await wp.exited.wait()
        return {
            "group_id": group_id,
            "result": "killed" if wp.killed else "stopped",
            "exit_code": wp.proc.returncode,
        }

    @staticmethod
    def _signal_stop(proc: ChildProc | AdoptedProc) -> None:
        try:
            if IS_POSIX:
                proc.send_signal(signal.SIGINT)  # engine's graceful path (close_all)
            else:
                proc.terminate()  # Windows dev fallback: no graceful cleanup available
        except ProcessLookupError:
            pass

    async def _stop_orphan(self, group_id: int, pid: int) -> dict[str, Any]:
        self._set(group_id, status="stopping", desired="stopped")
        try:
            os.kill(pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + self.settings.stop_timeout_sec
        while _pid_alive(pid) and time.monotonic() < deadline:
            await asyncio.sleep(1)
        killed = _pid_alive(pid)
        if killed:
            try:
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except ProcessLookupError:
                pass
        self._remove_pid(group_id)
        self._set(
            group_id,
            status="stopped",
            pid=None,
            stopped_at=time.time(),
            last_error="Orphan worker killed; verify positions" if killed else None,
        )
        return {"group_id": group_id, "result": "killed" if killed else "stopped"}

    async def restart(self, group_id: int, *, reason: str = "manual") -> dict[str, Any]:
        self.stop_dequeue(group_id, reason="restarted")
        async with self._lock(group_id):
            await self._stop_locked(group_id, reason=f"restart:{reason}")
            return await self._start_locked(group_id, reason=reason)

    # MARK: Bulk

    async def start_many(self, group_ids: list[int], stagger: float = 3.0) -> list[dict[str, Any]]:
        results = []
        for i, gid in enumerate(group_ids):
            if i and stagger:
                await asyncio.sleep(stagger)  # avoid a burst of logins / Cloudflare challenges
            try:
                results.append(await self.start(gid))
            except StoreError as e:
                results.append({"group_id": gid, "result": "error", "error": str(e)})
        return results

    async def stop_many(self, group_ids: list[int], reason: str = "manual") -> list[dict[str, Any]]:
        async def one(gid: int) -> dict[str, Any]:
            try:
                return await self.stop(gid, reason=reason)
            except StoreError as e:
                return {"group_id": gid, "result": "error", "error": str(e)}

        return list(await asyncio.gather(*(one(g) for g in group_ids)))

    async def restart_many(self, group_ids: list[int]) -> list[dict[str, Any]]:
        results = []
        for i, gid in enumerate(group_ids):
            if i:
                await asyncio.sleep(3.0)
            try:
                results.append(await self.restart(gid))
            except StoreError as e:
                results.append({"group_id": gid, "result": "error", "error": str(e)})
        return results

    # MARK: Start queue (one START, groups started one by one with a pause)

    def queue_start(self, group_ids: list[int], interval_sec: int) -> list[dict[str, Any]]:
        if self._queue_task and not self._queue_task.done():
            raise WorkerError("Черга стартів уже виконується — спершу скасуйте її", status=409)
        now = time.time()
        order = [g for g in dict.fromkeys(group_ids) if not self.is_active(g)]
        self.queued = {gid: now + i * interval_sec for i, gid in enumerate(order)}
        names = {g["id"]: g["name"] for g in self.store.list_groups()}
        if order:
            self.bus.emit(
                "worker_started",
                f"Start queue: {', '.join(names.get(g, str(g)) for g in order)} "
                f"every {interval_sec // 60} min",
            )
            self._queue_task = asyncio.create_task(self._run_queue(order), name="start-queue")
        self.bus.notify("groups")
        return [
            {"group_id": g, "result": "queued", "at": self.queued[g]}
            if g in self.queued
            else {"group_id": g, "result": "already_running"}
            for g in dict.fromkeys(group_ids)
        ]

    async def _run_queue(self, order: list[int]) -> None:
        try:
            for gid in order:
                if gid not in self.queued:
                    continue
                wait = self.queued[gid] - time.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                if self.queued.pop(gid, None) is None:
                    continue  # cancelled while waiting
                self.bus.notify("groups")
                try:
                    await self.start(gid, reason="queue")
                except StoreError as e:
                    name = next(
                        (g["name"] for g in self.store.list_groups() if g["id"] == gid), str(gid)
                    )
                    self.bus.emit(
                        "worker_crashed", f"Queued START failed: {e}", level="error", worker=name
                    )
        except asyncio.CancelledError:
            pass
        finally:
            self.queued.clear()
            self._queue_task = None
            self.bus.notify("groups")

    def dequeue(self, group_id: int, *, reason: str = "manual") -> bool:
        if self.queued.pop(group_id, None) is None:
            return False
        name = next(
            (g["name"] for g in self.store.list_groups() if g["id"] == group_id), str(group_id)
        )
        self.bus.emit("worker_stopped", f"Removed from start queue ({reason})", worker=name)
        self.bus.notify("groups")
        return True

    def cancel_queue(self, *, quiet: bool = False) -> int:
        pending = len(self.queued)
        if self._queue_task and not self._queue_task.done():
            self._queue_task.cancel()
        self.queued.clear()
        if pending and not quiet:
            self.bus.emit(
                "worker_stopped", f"Start queue cancelled ({pending} group(s) not started)"
            )
        self.bus.notify("groups")
        return pending

    # MARK: Stop queue (one STOP, groups stopped one by one with a pause)

    def queue_stop(self, group_ids: list[int], interval_sec: int) -> list[dict[str, Any]]:
        if self._stop_queue_task and not self._stop_queue_task.done():
            raise WorkerError("Черга зупинок уже виконується — спершу скасуйте її", status=409)
        order = list(dict.fromkeys(group_ids))
        for gid in order:
            self.dequeue(
                gid, reason="stop queue"
            )  # never start a group that is about to be stopped
        order = [g for g in order if self.is_active(g)]
        now = time.time()
        self.stop_queued = {gid: now + i * interval_sec for i, gid in enumerate(order)}
        names = {g["id"]: g["name"] for g in self.store.list_groups()}
        if order:
            self.bus.emit(
                "worker_stopped",
                f"Stop queue: {', '.join(names.get(g, str(g)) for g in order)} "
                f"every {interval_sec // 60} min",
            )
            self._stop_queue_task = asyncio.create_task(
                self._run_stop_queue(order), name="stop-queue"
            )
        self.bus.notify("groups")
        return [
            {"group_id": g, "result": "queued", "at": self.stop_queued[g]}
            if g in self.stop_queued
            else {"group_id": g, "result": "not_running"}
            for g in dict.fromkeys(group_ids)
        ]

    async def _run_stop_queue(self, order: list[int]) -> None:
        try:
            for gid in order:
                if gid not in self.stop_queued:
                    continue
                wait = self.stop_queued[gid] - time.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                if self.stop_queued.pop(gid, None) is None:
                    continue  # cancelled or started again while waiting
                self.bus.notify("groups")
                try:
                    await self.stop(gid, reason="stop queue")
                except StoreError as e:
                    name = next(
                        (g["name"] for g in self.store.list_groups() if g["id"] == gid), str(gid)
                    )
                    self.bus.emit(
                        "worker_crashed", f"Queued STOP failed: {e}", level="error", worker=name
                    )
        except asyncio.CancelledError:
            pass
        finally:
            self.stop_queued.clear()
            self._stop_queue_task = None
            self.bus.notify("groups")

    def stop_dequeue(self, group_id: int, *, reason: str = "manual") -> bool:
        if self.stop_queued.pop(group_id, None) is None:
            return False
        name = next(
            (g["name"] for g in self.store.list_groups() if g["id"] == group_id), str(group_id)
        )
        self.bus.emit("worker_started", f"Removed from stop queue ({reason})", worker=name)
        self.bus.notify("groups")
        return True

    def cancel_stop_queue(self, *, quiet: bool = False) -> int:
        pending = len(self.stop_queued)
        if self._stop_queue_task and not self._stop_queue_task.done():
            self._stop_queue_task.cancel()
        self.stop_queued.clear()
        if pending and not quiet:
            self.bus.emit(
                "worker_started", f"Stop queue cancelled ({pending} group(s) keep trading)"
            )
        self.bus.notify("groups")
        return pending

    # MARK: Update after the cycle

    def drain(
        self,
        group_ids: list[int],
        mode: str,
        interval_sec: int = 0,
        regroup: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Groups finish their current trade and stop (engine SIGUSR1), then:
        mode "restart": each group starts again right away with the current settings;
        mode "update": once all are done the dashboard restarts itself (new code) and starts them;
        mode "stop": each group stays stopped (STOP without cutting the trade short);
        mode "regroup": once all are done they are re-formed (`regroup`: the regroup parameters
        and "scope" = the chosen group ids or None for all main groups) and the new groups start
        one by one, `interval_sec` apart."""
        if mode not in ("restart", "update", "stop", "regroup", "withdraw"):
            raise WorkerError("Невідомий режим оновлення", status=400)
        if not IS_POSIX:
            raise WorkerError("Оновлення після циклу працює лише на сервері (Linux)", status=400)
        if self.update_plan or self.exit_code:
            raise WorkerError("Оновлення вже виконується — спершу скасуйте його", status=409)
        if self.regroup_plan:
            raise WorkerError("Перегрупування вже чекає — спершу скасуйте його", status=409)
        if mode == "regroup" and (regroup is None or self.regroup_hook is None):
            raise WorkerError("Перегрупування недоступне", status=400)
        if mode == "withdraw" and (regroup is None or self.withdraw_hook is None):
            raise WorkerError("Виведення після угоди недоступне", status=400)
        if mode == "update":
            group_ids = [g["id"] for g in self.store.list_groups()]  # the whole dashboard restarts
        resume: list[int] = []
        results: list[dict[str, Any]] = []
        for gid in dict.fromkeys(group_ids):
            self.stop_dequeue(gid, reason="update")
            if mode in ("update", "regroup", "withdraw") and self.dequeue(gid, reason="update"):
                resume.append(gid)  # was waiting in the start queue: start it after the update
                results.append({"group_id": gid, "result": "queued_after_update"})
                continue
            wp = self._procs.get(gid)
            if not wp or wp.proc.returncode is not None or wp.stop_requested:
                results.append({"group_id": gid, "result": "not_running"})
                continue
            if gid in self.draining:
                results.append({"group_id": gid, "result": "draining"})
                continue
            self.draining[gid] = {"mode": mode, "since": time.time()}
            delay = self.drain_min_age - (time.time() - wp.started_at)
            if delay > 0:
                asyncio.get_running_loop().call_later(delay, self._signal_drain, gid, wp)
            else:
                self._signal_drain(gid, wp)
            resume.append(gid)
            results.append({"group_id": gid, "result": "draining"})
        n = len(self.draining)
        if mode in ("regroup", "withdraw"):
            self.regroup_plan = {
                "kind": mode,
                "groups": list(dict.fromkeys(group_ids)),
                "params": regroup,
                "interval": interval_sec,
                "since": time.time(),
            }
            what = (
                "the groups are re-formed"
                if mode == "regroup"
                else "the money is withdrawn"
                + (" and the groups re-formed" if regroup and regroup.get("regroup") else "")
            )
            self.bus.emit(
                "update",
                f"{'Regroup' if mode == 'regroup' else 'Withdraw'} after the cycle: {n} group(s) "
                f"finish their trades, then {what} and they start again",
                level="warning",
            )
            self.bus.notify("groups")
            self._maybe_finish_regroup()
            return results
        if mode == "update":
            self.update_plan = {"groups": resume, "interval": interval_sec, "since": time.time()}
            self.bus.emit(
                "update",
                f"Update requested: {n} group(s) finish their trades, then the dashboard "
                "restarts with the update and starts them again",
            )
        elif n and mode == "stop":
            self.bus.emit(
                "worker_stopped",
                f"Stop after the cycle: {n} group(s) stop as soon as their trade ends",
            )
        elif n:
            self.bus.emit(
                "update",
                f"Apply settings after the cycle: {n} group(s) restart as soon as their trade ends",
            )
        self.bus.notify("groups")
        if mode == "update":
            self._maybe_finish_update()
        return results

    def _signal_drain(self, group_id: int, wp: WorkerProc) -> None:
        if group_id not in self.draining or wp.proc.returncode is not None:
            return  # cancelled meanwhile, or already gone
        usr1 = getattr(signal, "SIGUSR1", None)  # POSIX-only, like lib/drain.py
        if usr1 is None:
            return
        try:
            os.kill(wp.proc.pid, usr1)
        except ProcessLookupError:
            return  # exited on its own: _wait_exit handles it as drained
        self.draining[group_id]["signalled"] = True  # cancel_drain must now send SIGUSR2

    def _cooldown_sec(self, group_id: int) -> float:
        """A sample of the group's pause between trades (a fresh worker trades at once)."""
        try:
            cd = self.store.group_plan(group_id)["effective"]["trade_cooldown"]
            lo, hi = parse_duration(cd["min"]), parse_duration(cd["max"])
            return random.uniform(min(lo, hi), max(lo, hi))
        except Exception:
            return random.uniform(5 * 60, 15 * 60)

    async def _start_after_drain(self, group_id: int, name: str) -> None:
        try:
            # the usual pause between trades first: groups that were idle when the update was
            # requested all exit at once and would otherwise open their trades in the same second
            delay = max(2.0, self._cooldown_sec(group_id))
            self.restart_at[group_id] = time.time() + delay
            self.bus.emit(
                "update",
                f"Starts again with the current settings at "
                f"{time.strftime('%H:%M', time.localtime(self.restart_at[group_id]))} "
                "(pause between trades)",
                worker=name,
            )
            self.bus.notify("groups")
            await asyncio.sleep(delay)
            self.restart_at.pop(group_id, None)
            await self.start(group_id, reason="update")
            self.bus.emit("update", "Started again with the current settings", worker=name)
        except (WorkerError, StoreError) as e:
            self.bus.emit(
                "worker_crashed", f"Start after the update failed: {e}", level="error", worker=name
            )
        except asyncio.CancelledError:
            pass
        finally:
            self._after_drain.pop(group_id, None)
            self.restart_at.pop(group_id, None)
            self.bus.notify("groups")

    def _cancel_after_drain(self, group_id: int) -> bool:
        task = self._after_drain.get(group_id)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            return True
        return False

    def _maybe_finish_update(self) -> None:
        plan = self.update_plan
        if not plan or self.exit_code or any(g in self.draining for g in plan["groups"]):
            return
        busy = self.money_busy()
        if busy:
            # a deposit / withdrawal cut midway leaves its result unknown: wait, check again
            if not self._money_wait_noted:
                self._money_wait_noted = True
                self.bus.emit("update", f"All groups finished; the update waits for: {busy}")
            asyncio.get_running_loop().call_later(self.money_recheck_sec, self._maybe_finish_update)
            return
        self._money_wait_noted = False
        self.db.set_setting(
            RESUME_KEY, {"groups": plan["groups"], "interval": plan["interval"], "at": time.time()}
        )
        self.exit_code = UPDATE_EXIT_CODE
        self.bus.emit(
            "update",
            "All groups finished their trades: restarting the dashboard with the update, "
            f"{len(plan['groups'])} group(s) will start again",
            level="warning",
        )
        self.bus.notify("groups")
        asyncio.get_running_loop().call_later(3, self.request_shutdown)

    def _maybe_finish_regroup(self) -> None:
        plan = self.regroup_plan
        if not plan or plan.get("running") or any(g in self.draining for g in plan["groups"]):
            return
        if any(self.is_active(g) for g in plan["groups"]):
            return  # one was started by hand meanwhile: it is drained again on the next check
        if plan.get("kind") == "withdraw":
            plan["running"] = True
            self.bus.notify("groups")
            self._after_task = asyncio.create_task(self._run_withdraw(plan), name="withdraw-after")
            return
        try:
            assert self.regroup_hook is not None
            new_ids = self.regroup_hook(plan["params"], plan["params"].get("scope"))
        except StoreError as e:
            # the positions are synced a little after the exit: wait for them, then give up
            waited = time.time() - plan.setdefault("done_at", time.time())
            if "позиції" in str(e) and waited < self.regroup_max_wait:
                if not plan.get("noted"):
                    plan["noted"] = True
                    self.bus.emit("update", f"Regroup waits: {e}")
                asyncio.get_running_loop().call_later(
                    self.regroup_retry_sec, self._maybe_finish_regroup
                )
                return
            self.regroup_plan = None
            back = [g for g in plan["groups"] if not self.is_active(g)]
            self.bus.emit(
                "worker_crashed",
                f"Regroup after the cycle failed: {e}; the old groups start again",
                level="error",
            )
            self._start_list(back, int(plan["interval"]))
            return
        self.regroup_plan = None
        self.bus.emit(
            "update",
            f"Regroup after the cycle done: {len(new_ids)} new group(s) start one by one",
            level="warning",
        )
        self._start_list(new_ids, int(plan["interval"]))

    def withdraw_now(
        self,
        group_ids: list[int],
        interval_sec: int,
        params: dict[str, Any],
        stop_gap_sec: int = 0,
    ) -> list[dict[str, Any]]:
        """The operator chose "STOP now": the groups stop at once (the engine closes their
        positions), then the withdrawal runs and they start again, like after the cycle."""
        if self.update_plan or self.exit_code or self.regroup_plan:
            raise WorkerError("Вже виконується оновлення / перегрупування / виведення", status=409)
        if self.withdraw_hook is None:
            raise WorkerError("Виведення недоступне", status=400)
        ids = list(dict.fromkeys(group_ids))
        for gid in ids:
            self.stop_dequeue(gid, reason="withdraw")
        plan = {
            "kind": "withdraw",
            "groups": ids,
            "params": params,
            "interval": interval_sec,
            "since": time.time(),
            "running": True,
            "stop_now": True,
            "stop_gap": stop_gap_sec,
            "ran": [g for g in ids if self.is_active(g)],
        }
        self.regroup_plan = plan
        self.bus.emit(
            "update",
            f"Withdraw now: {len(plan['ran'])} group(s) stop (positions are closed), then the "
            "money is withdrawn and they start again",
            level="warning",
        )
        self._after_task = asyncio.create_task(self._stop_then_withdraw(plan), name="withdraw-now")
        self.bus.notify("groups")
        return [
            {"group_id": g, "result": "stopping" if g in plan["ran"] else "not_running"}
            for g in ids
        ]

    async def _stop_then_withdraw(self, plan: dict[str, Any]) -> None:
        # one group after another, a random pause (gap +-30 %) between them: not all the
        # positions of the farm closed in the same second
        gap = float(plan.get("stop_gap") or 0)
        results: list[Any] = []
        running = [g for g in plan["groups"] if self.is_active(g)]
        rest = [g for g in plan["groups"] if g not in running]
        for n, g in enumerate(running):
            if n and gap:
                await asyncio.sleep(random.uniform(gap * 0.7, gap * 1.3))
            try:
                results.append(await self.stop(g, reason="withdraw"))
            except Exception as e:
                results.append(e)
        for g in rest:  # stopped already: make sure the status says so
            try:
                results.append(await self.stop(g, reason="withdraw"))
            except Exception as e:
                results.append(e)
        bad = [r for r in results if isinstance(r, BaseException) or r.get("result") == "killed"]
        if bad:
            self.regroup_plan = None
            self.bus.emit(
                "worker_crashed",
                "Withdraw now: a group did not stop cleanly; nothing withdrawn, the groups stay "
                "stopped. Verify positions and CLOSE, then try again",
                level="error",
            )
            self.bus.notify("groups")
            return
        await self._run_withdraw(plan)

    async def _run_withdraw(self, plan: dict[str, Any]) -> None:
        try:
            assert self.withdraw_hook is not None
            start = await self.withdraw_hook(plan["params"], list(plan["groups"]))
            if not plan["params"].get("regroup"):  # a group that was stopped before stays so
                ran = set(plan.get("ran", []))
                start = [g for g in start if g in ran]
            self.bus.emit(
                "update",
                f"Withdraw after the cycle done: {len(start)} group(s) start one by one",
                level="warning",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            existing = {g["id"] for g in self.store.list_groups()}
            ran = set(plan.get("ran", []))
            start = [
                g for g in plan["groups"] if g in existing and g in ran and not self.is_active(g)
            ]
            self.bus.emit(
                "worker_crashed",
                f"Withdraw after the cycle failed: {self.bus.clean(str(e))[:300]}; "
                f"{len(start)} group(s) start again (check Ребаланс → Історія)",
                level="error",
            )
        self.regroup_plan = None
        self._start_list(start, int(plan["interval"]))

    def _start_list(self, group_ids: list[int], interval_sec: int) -> None:
        if not group_ids:
            self.bus.notify("groups")
            return
        try:
            self.queue_start(group_ids, interval_sec)
        except WorkerError as e:
            self.bus.emit("worker_crashed", f"Start queue failed: {e}", level="error")
        self.bus.notify("groups")

    def cancel_drain(self) -> int:
        if self.exit_code:
            raise WorkerError("Дашборд уже перезапускається з оновленням", status=409)
        if self.regroup_plan and self.regroup_plan.get("running"):
            raise WorkerError("Виведення вже йде — дочекайтесь його завершення", status=409)
        regroup = self.regroup_plan
        self.regroup_plan = None
        cancelled = 0
        for gid in list(self.draining):
            wp = self._procs.get(gid)
            usr2 = getattr(signal, "SIGUSR2", None)  # POSIX-only, like lib/drain.py
            # only a worker that already got SIGUSR1 needs SIGUSR2: one whose SIGUSR1 is still
            # pending (drain_min_age) may not have its handler yet, and SIGUSR2 would kill it
            signalled = self.draining[gid].get("signalled")
            if wp and wp.proc.returncode is None and usr2 is not None and signalled:
                try:
                    os.kill(wp.proc.pid, usr2)
                except ProcessLookupError:
                    pass
            del self.draining[gid]
            cancelled += 1
        had_plan = self.update_plan is not None
        self.update_plan = None
        if cancelled or had_plan:
            self.bus.emit("update", f"Update cancelled: {cancelled} group(s) keep trading")
        if regroup:
            # groups that already finished their trade for the regroup: start them again
            stopped = [
                g
                for g in regroup["groups"]
                if not self.is_active(g) and g not in self.draining and g in regroup.get("ran", [])
            ]
            what = "Regroup" if regroup.get("kind", "regroup") == "regroup" else "Withdraw"
            self.bus.emit(
                "update",
                f"{what} cancelled; {len(stopped)} group(s) that already stopped start again",
            )
            self._start_list(stopped, int(regroup["interval"]))
        self.bus.notify("groups")
        return cancelled

    def update_status(self) -> dict[str, Any]:
        return {
            "draining": {str(g): d["mode"] for g, d in self.draining.items()},
            "plan": self.update_plan,
            "regroup": self.regroup_plan,
            "restarting": bool(self.exit_code),
        }

    def resume_after_update(self) -> None:
        """Called once at dashboard start: start the groups an "update after the cycle" stopped."""
        plan = self.db.get_setting(RESUME_KEY)
        if not plan:
            return
        self.db.delete_setting(RESUME_KEY)
        if time.time() - float(plan.get("at", 0)) > RESUME_MAX_AGE:
            self.bus.emit(
                "update", "Update finished long ago: groups are NOT started", level="warning"
            )
            return
        names = {g["id"]: g["name"] for g in self.store.list_groups()}
        ids = [g for g in plan.get("groups", []) if g in names]
        if not ids:
            self.bus.emit("update", "Dashboard updated; no groups to start again")
            return
        self.bus.emit(
            "update", f"Dashboard updated; starting again: {', '.join(names[g] for g in ids)}"
        )
        self.queue_start(ids, int(plan.get("interval") or 0))

    def _save_queues(self) -> None:
        """keep_workers: the workers survive the restart, so their queues must too, and so must
        an "update after the cycle" in progress (groups still finishing their trades, and in mode
        "update" the groups to start again once the dashboard restarted with the new code)."""
        starts = {**self.restart_at, **self.queued}  # group_id -> planned time
        plan = self.update_plan if not self.exit_code else None  # exit 75 saved RESUME_KEY
        idle = not starts and not self.stop_queued and not self.draining and not plan
        if idle and not self.regroup_plan:
            return
        self.db.set_setting(
            QUEUES_KEY,
            {
                "start": sorted(([g, t] for g, t in starts.items()), key=lambda x: x[1]),
                "stop": sorted(([g, t] for g, t in self.stop_queued.items()), key=lambda x: x[1]),
                "drain": [[g, d["mode"], d["since"]] for g, d in self.draining.items()],
                "update_plan": plan,
                "regroup_plan": self.regroup_plan,
                "at": time.time(),
            },
        )

    def resume_queues(self) -> None:
        """Called once at dashboard start: continue the queues a restart interrupted, keeping
        their planned times (overdue ones run now, still one by one)."""
        plan = self.db.get_setting(QUEUES_KEY)
        if not plan:
            return
        self.db.delete_setting(QUEUES_KEY)
        if time.time() - float(plan.get("at", 0)) > RESUME_MAX_AGE:
            self.bus.emit("worker_stopped", "Queues from before the restart are too old: dropped")
            return
        names = {g["id"]: g["name"] for g in self.store.list_groups()}
        now = time.time()
        starts = [(g, t) for g, t in plan.get("start", []) if g in names and not self.is_active(g)]
        stops = [(g, t) for g, t in plan.get("stop", []) if g in names and self.is_active(g)]
        if starts:
            self.queued = {g: max(t, now + 5 * i) for i, (g, t) in enumerate(starts)}
            self._queue_task = asyncio.create_task(
                self._run_queue([g for g, _ in starts]), name="start-queue"
            )
            self.bus.emit(
                "worker_started",
                f"Start queue continues after the restart: {', '.join(names[g] for g, _ in starts)}",
            )
        self._resume_drain(plan, names)
        if stops:
            self.stop_queued = {g: max(t, now + 5 * i) for i, (g, t) in enumerate(stops)}
            self._stop_queue_task = asyncio.create_task(
                self._run_stop_queue([g for g, _ in stops]), name="stop-queue"
            )
            self.bus.emit(
                "worker_stopped",
                f"Stop queue continues after the restart: {', '.join(names[g] for g, _ in stops)}",
            )
        self.bus.notify("groups")

    def _resume_drain(self, plan: dict[str, Any], names: dict[int, str]) -> None:
        """The update after the cycle continues: adopted workers that were finishing their trade
        are asked again (SIGUSR1 is idempotent, and one sent during the restart may have been
        delayed by drain_min_age); in mode "update" the dashboard restarts once all are done."""
        for g, mode, since in plan.get("drain", []):
            wp = self._procs.get(g)
            if g not in names:
                continue
            if not wp or wp.proc.returncode is not None:
                if mode == "restart" and not self.is_active(g):  # finished during the restart
                    task = asyncio.create_task(self._start_after_drain(g, names[g]))
                    self._after_drain[g] = task
                continue
            self.draining[g] = {"mode": mode, "since": since}
            delay = self.drain_min_age - (time.time() - wp.started_at)
            if delay > 0:
                asyncio.get_running_loop().call_later(delay, self._signal_drain, g, wp)
            else:
                self._signal_drain(g, wp)
        up = plan.get("update_plan")
        if up:
            self.update_plan = {**up, "groups": [g for g in up.get("groups", []) if g in names]}
        rg = plan.get("regroup_plan")
        if rg and rg.get("running"):
            # the withdrawal was cut by the restart: never redo it, start the groups again
            back = [g for g in rg.get("groups", []) if g in names and not self.is_active(g)]
            self.bus.emit(
                "worker_crashed",
                "Withdraw after the cycle was interrupted by a restart; check Ребаланс → Історія. "
                f"{len(back)} group(s) start again",
                level="error",
            )
            if back:
                asyncio.get_running_loop().call_later(
                    5, self._start_list, back, int(rg["interval"])
                )
            rg = None
        if rg:
            self.regroup_plan = {**rg, "groups": [g for g in rg.get("groups", []) if g in names]}
            finished = [  # drained while the dashboard was down
                g
                for g, mode, _ in plan.get("drain", [])
                if mode in ("regroup", "withdraw") and not self.is_active(g)
            ]
            self.regroup_plan["ran"] = list(dict.fromkeys(rg.get("ran", []) + finished))
            asyncio.get_running_loop().call_later(5, self._maybe_finish_regroup)
        if self.draining or up:
            waiting = ", ".join(names[g] for g in self.draining) or "none"
            self.bus.emit(
                "update",
                "Update after the cycle continues after the restart; still finishing: " + waiting,
            )
        if up:
            self._maybe_finish_update()

    async def shutdown(self) -> None:
        """Dashboard shutdown. keep_workers: workers keep trading and the next run adopts them
        (queues are saved and continue); otherwise every worker is stopped gracefully."""
        keep = self.settings.keep_workers and IS_POSIX
        if keep:
            self._save_queues()
        self.cancel_queue(quiet=keep)
        self.cancel_stop_queue(quiet=keep)
        for gid in list(self._restart_tasks):
            self._cancel_restart(gid)
        for gid in list(self._after_drain):
            self._cancel_after_drain(gid)
        active = [gid for gid, wp in self._procs.items() if wp.proc.returncode is None]
        if active and self.settings.keep_workers and IS_POSIX:
            for gid in active:
                wp = self._procs[gid]
                for task in (wp.reader, wp.waiter):
                    if task:
                        task.cancel()
            names = ", ".join(self._procs[g].name for g in active)
            self.bus.emit("log", f"Dashboard stopping; workers keep trading: {names}")
            return
        if active:
            await self.stop_many(active, reason="dashboard shutdown")

    # MARK: Output & exit

    async def _read_output(self, wp: WorkerProc, offset: int = 0) -> None:
        """Follow the worker's own log file from `offset` (tail -F like: survives truncation by
        the size rotation below), until the process is gone and the file is read to the end."""
        path = self.log_dir / f"{wp.name}.log"
        pos, buf = offset, b""
        while True:
            gone = wp.gone
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size < pos:  # truncated (rotation)
                pos, buf = 0, b""
            if size > pos:
                with open(path, "rb") as fp:
                    fp.seek(pos)
                    chunk = fp.read(min(size - pos, 1024 * 1024))
                pos += len(chunk)
                *lines, buf = (buf + chunk).split(b"\n")
                for raw in lines:
                    self._handle_line(wp, raw)
                if pos >= LOG_FILE_MAX and pos == size:
                    _rotate_copytruncate(path)
                    pos = 0
                continue
            if gone:
                if buf:
                    self._handle_line(wp, buf)
                return
            await asyncio.sleep(0.25)

    def _handle_line(self, wp: WorkerProc, raw: bytes) -> None:
        line = self.bus.clean(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        if not line:
            return
        wp.tail.append(line)
        p = parse_line(line, wp.accounts)
        if should_persist(p):
            self.bus.emit(p.event, p.message, level=p.level, account=p.account, worker=wp.name)
        if p.success:
            self._set(wp.group_id, last_success=p.message[:300], last_success_at=time.time())
        elif p.level == "error":
            self._set(wp.group_id, last_error=p.message[:1000], last_error_at=time.time())

    async def _wait_exit(self, wp: WorkerProc) -> None:
        code = await wp.proc.wait()
        wp.gone = True
        if wp.proc.adopted:
            # not our child: no exit code. The log tells a planned exit from a crash.
            recent = " ".join(list(wp.tail)[-30:])
            if "Too many consecutive failures" in recent:
                code = 0
            elif (
                "exiting to restart with the update" in recent and wp.group_id not in self.draining
            ):
                # drained after "apply settings" asked before the dashboard restarted
                self.draining[wp.group_id] = {"mode": "restart", "since": time.time()}
        if wp.reader:
            try:
                await asyncio.wait_for(wp.reader, timeout=10)
            except (TimeoutError, asyncio.CancelledError):
                pass
        self._remove_pid(wp.group_id)
        now = time.time()
        if self._procs.get(wp.group_id) is wp:
            del self._procs[wp.group_id]

        drain_info = self.draining.pop(wp.group_id, None)
        if wp.stop_requested:
            if self.update_plan and wp.group_id in self.update_plan["groups"]:
                self.update_plan["groups"].remove(wp.group_id)  # stopped by hand: stays stopped
            self._set(
                wp.group_id,
                status="stopped",
                pid=None,
                stopped_at=now,
                exit_code=code,
                **(
                    {
                        "last_error": "Force-killed after stop timeout; verify positions",
                        "last_error_at": now,
                    }
                    if wp.killed
                    else {}
                ),
            )
            self.bus.emit(
                "worker_stopped",
                f"Worker stopped (exit {code})",
                worker=wp.name,
                level="warning" if wp.killed else "info",
            )
            wp.exited.set()
            if drain_info:
                self._maybe_finish_update()
                self._maybe_finish_regroup()
            return

        if drain_info:
            self._set(
                wp.group_id,
                status="stopped",
                desired="stopped",
                pid=None,
                stopped_at=now,
                exit_code=code,
            )
            if drain_info["mode"] == "stop":
                self.bus.emit(
                    "worker_stopped",
                    f"Trade finished, stopped after the cycle (exit {code})",
                    worker=wp.name,
                )
            elif drain_info["mode"] in ("regroup", "withdraw"):
                self.bus.emit(
                    "update",
                    f"Trade finished, stopped for the {drain_info['mode']} (exit {code})",
                    worker=wp.name,
                )
            else:
                self.bus.emit(
                    "update",
                    f"Trade finished, stopped for the update (exit {code})",
                    worker=wp.name,
                )
            wp.exited.set()
            self.bus.notify("groups")
            if drain_info["mode"] == "restart":
                task = asyncio.create_task(self._start_after_drain(wp.group_id, wp.name))
                self._after_drain[wp.group_id] = task
            elif drain_info["mode"] == "update":
                self._maybe_finish_update()
            elif drain_info["mode"] in ("regroup", "withdraw"):
                if self.regroup_plan is not None:
                    self.regroup_plan.setdefault("ran", []).append(wp.group_id)
                self._maybe_finish_regroup()
            return

        reason = self._crash_reason(wp)
        self._set(
            wp.group_id,
            status="error",
            pid=None,
            stopped_at=now,
            exit_code=code,
            last_error=reason,
            last_error_at=now,
        )
        self.bus.emit(
            "worker_crashed",
            f"Worker exited unexpectedly (exit {code}): {reason}",
            level="error",
            worker=wp.name,
        )
        wp.exited.set()
        if code == 0:
            # Engine returns 0 after max_failures: it chose to stop — do not override that.
            return
        self._schedule_restart(wp.group_id, wp.name)

    @staticmethod
    def _crash_reason(wp: WorkerProc) -> str:
        lines = [ln for ln in wp.tail if ln.strip()]
        interesting = [
            ln
            for ln in lines
            if any(k in ln for k in ("Error", "error", "Exception", "Traceback", "| x |", "failed"))
        ]
        picked = (interesting or lines)[-6:]
        return " ⏎ ".join(picked)[-1500:] or "no output"

    # MARK: Restart policy

    def _schedule_restart(self, group_id: int, name: str) -> None:
        now = time.time()
        crashes = self._crashes.setdefault(group_id, deque())
        while crashes and now - crashes[0] > self.settings.restart_window_sec:
            crashes.popleft()
        crashes.append(now)
        attempt = len(crashes)
        if attempt > self.settings.max_restarts:
            self.bus.emit(
                "worker_crashed",
                f"Restart limit reached ({self.settings.max_restarts} per "
                f"{self.settings.restart_window_sec}s). Manual action required.",
                level="error",
                worker=name,
            )
            return
        delay = self.settings.restart_backoff_sec * 2 ** (attempt - 1)
        self._set(group_id, status="backoff", desired="running", restart_count=attempt)
        self.bus.emit(
            "worker_restart",
            f"Auto-restart {attempt}/{self.settings.max_restarts} in {delay}s",
            level="warning",
            worker=name,
        )
        self._restart_tasks[group_id] = asyncio.create_task(self._delayed_restart(group_id, delay))

    async def _delayed_restart(self, group_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._restart_tasks.pop(group_id, None)
        try:
            await self.start(group_id, reason="auto-restart")
        except StoreError as e:
            self._set(
                group_id,
                status="error",
                last_error=f"Auto-restart failed: {e}",
                last_error_at=time.time(),
            )

    def _cancel_restart(self, group_id: int) -> None:
        task = self._restart_tasks.pop(group_id, None)
        if task and not task.done():
            task.cancel()

    # MARK: PID files

    def _write_pid(self, group_id: int, pid: int) -> None:
        self.pid_dir.mkdir(parents=True, exist_ok=True)
        # "file": the worker writes its own log file, so a later dashboard run may adopt it
        (self.pid_dir / f"{group_id}.pid").write_text(f"{pid} file\n")

    def _read_pid(self, group_id: int) -> tuple[int, str] | None:
        try:
            parts = (self.pid_dir / f"{group_id}.pid").read_text().split()
            return int(parts[0]), parts[1] if len(parts) > 1 else "pipe"
        except (FileNotFoundError, ValueError, IndexError):
            return None

    def _remove_pid(self, group_id: int) -> None:
        try:
            (self.pid_dir / f"{group_id}.pid").unlink()
        except FileNotFoundError:
            pass


def _rotate_copytruncate(path: Path) -> None:
    """The worker keeps its file open (O_APPEND): copy it aside, then truncate in place."""
    for i in range(LOG_FILE_KEEP - 1, 0, -1):
        src = path.with_suffix(f".log.{i}")
        if src.exists():
            os.replace(src, path.with_suffix(f".log.{i + 1}"))
    shutil.copyfile(path, path.with_suffix(".log.1"))
    with open(path, "r+b") as fp:
        fp.truncate(0)


def _last_lines(path: Path, n: int) -> list[str]:
    try:
        with open(path, "rb") as fp:
            fp.seek(max(0, fp.seek(0, os.SEEK_END) - 64 * 1024))
            data = fp.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return [ln for ln in lines if ln.strip()][-n:]
