# Graceful "finish the current trade, then exit" request for a running worker.
# SIGUSR1 requests it (the dashboard's "update after the cycle"), SIGUSR2 cancels it.
# The strategy never opens a new trade while it is requested and exits once it holds nothing.
import asyncio
import signal

from lib.logger import logger

_event: asyncio.Event | None = None


def _get() -> asyncio.Event:
    global _event
    if _event is None:
        _event = asyncio.Event()
    return _event


def requested() -> bool:
    return _event is not None and _event.is_set()


def request() -> None:
    _get().set()


def cancel() -> None:
    if _event is not None:
        _event.clear()


async def wait() -> None:
    await _get().wait()


def install() -> None:
    """Register SIGUSR1/SIGUSR2 on the running loop (POSIX only, silently skipped elsewhere)."""
    usr1, usr2 = getattr(signal, "SIGUSR1", None), getattr(signal, "SIGUSR2", None)
    if usr1 is None or usr2 is None:
        return
    loop = asyncio.get_running_loop()

    def on_request() -> None:
        if not requested():
            logger.info("Update requested: finishing the current trade, no new trades")
        request()

    def on_cancel() -> None:
        if requested():
            logger.info("Update cancelled: trading continues")
        cancel()

    try:
        loop.add_signal_handler(usr1, on_request)
        loop.add_signal_handler(usr2, on_cancel)
    except (NotImplementedError, RuntimeError):
        pass
