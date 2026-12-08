import asyncio
import os
import signal

import pytest

from lib import drain


@pytest.mark.skipif(os.name != "posix", reason="SIGUSR1/SIGUSR2 are POSIX only")
async def test_signals_request_and_cancel(monkeypatch):
    monkeypatch.setattr(drain, "_event", None)
    drain.install()
    loop = asyncio.get_running_loop()
    try:
        os.kill(os.getpid(), signal.SIGUSR1)
        await asyncio.sleep(0.05)
        assert drain.requested()
        os.kill(os.getpid(), signal.SIGUSR2)
        await asyncio.sleep(0.05)
        assert not drain.requested()
    finally:
        loop.remove_signal_handler(signal.SIGUSR1)
        loop.remove_signal_handler(signal.SIGUSR2)


async def test_request_cancel_wait(monkeypatch):
    monkeypatch.setattr(drain, "_event", None)
    assert not drain.requested()
    drain.cancel()  # no-op before anything was requested
    waiter = asyncio.create_task(drain.wait())
    await asyncio.sleep(0)
    assert not waiter.done()
    drain.request()
    await asyncio.wait_for(waiter, timeout=1)
    assert drain.requested()
