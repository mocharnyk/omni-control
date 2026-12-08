import asyncio
import time
from types import SimpleNamespace
from typing import Any, cast

from dashboard import monitor as monitor_mod
from dashboard.monitor import Monitor

REAL_SLEEP = asyncio.sleep


class FakeStore:
    def __init__(self, n):
        self.db = None
        self.accounts = [{"id": i, "enabled": True} for i in range(n)]

    def list_accounts(self):
        return self.accounts


def test_sweep_overlaps_slow_syncs(monkeypatch):
    settings = SimpleNamespace(monitor_interval_sec=10, events_retention_days=7)
    bus = SimpleNamespace(prune=lambda days: None)
    mon = Monitor(cast(Any, settings), cast(Any, FakeStore(8)), cast(Any, None), cast(Any, bus))
    running, peak, done = 0, 0, []

    async def slow_sync(account_id):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await REAL_SLEEP(0.2)
        running -= 1
        done.append(account_id)

    cast(Any, mon).sync_account = slow_sync

    async def run():
        real_sleep = REAL_SLEEP

        async def fast_sleep(sec):
            await real_sleep(min(sec, 0.01))

        monkeypatch.setattr(monitor_mod.asyncio, "sleep", fast_sleep)
        task = asyncio.create_task(mon._loop())
        t0 = time.monotonic()
        while mon.last_sweep_at is None:
            await real_sleep(0.01)
        elapsed = time.monotonic() - t0
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return elapsed

    elapsed = asyncio.run(run())
    assert sorted(done[:8]) == list(range(8))
    assert peak == monitor_mod.SYNC_CONCURRENCY
    assert elapsed < 8 * 0.2  # one by one would take 1.6 s
