# Activity log + real-time fan-out (SSE). Every message is redacted before it is stored or sent.
import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

from .db import Database
from .vault import known_secrets_from_env, redact

LEVELS = ("debug", "info", "success", "warning", "error")

# Event types shown in Activity / Logs
EVENT_TYPES = (
    "worker_started",
    "worker_stopped",
    "worker_crashed",
    "worker_restart",
    "login_success",
    "login_failure",
    "proxy_test",
    "position_opened",
    "position_closed",
    "trade",
    "pnl",
    "api_error",
    "network_error",
    "cloudflare",
    "config_changed",
    "account_changed",
    "emergency_close",
    "deposit",
    "close",
    "auth",
    "log",
)


class EventBus:
    def __init__(self, db: Database, max_queue: int = 500):
        self.db = db
        self.max_queue = max_queue
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._secrets: list[str] = []
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        """Called synchronously for every emitted event (must not block)."""
        self._listeners.append(fn)

    def add_secret(self, value: str | None) -> None:
        """Register an exact secret string (e.g. a decrypted proxy URL) for redaction."""
        if value and value not in self._secrets:
            self._secrets.append(value)

    def clean(self, text: str) -> str:
        return redact(text, self._secrets + known_secrets_from_env())

    def emit(
        self,
        event: str,
        message: str,
        *,
        level: str = "info",
        account: str | None = None,
        worker: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        item = {
            "ts": time.time(),
            "account": account,
            "worker": worker,
            "level": level if level in LEVELS else "info",
            "event": event if event in EVENT_TYPES else "log",
            "message": self.clean(message)[:2000],
        }
        if persist:
            cur = self.db.run(
                "INSERT INTO events(ts, account, worker, level, event, message) "
                "VALUES (:ts, :account, :worker, :level, :event, :message)",
                item,
            )
            item["id"] = cur.lastrowid
        self.broadcast("event", item)
        for fn in self._listeners:
            try:
                fn(item)
            except Exception:
                pass  # a notifier must never break event logging
        return item

    def notify(self, topic: str) -> None:
        """Tell clients that a resource changed; they re-fetch it over REST."""
        self.broadcast("changed", {"topic": topic, "ts": time.time()})

    def broadcast(self, kind: str, payload: dict[str, Any]) -> None:
        msg = f"event: {kind}\ndata: {json.dumps(payload, default=str)}\n\n"
        for q in list(self._subscribers):
            if q.qsize() >= self.max_queue:
                continue  # slow client; it will resync on reconnect
            q.put_nowait(msg)

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def prune(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        self.db.run("DELETE FROM events WHERE ts < ?", (cutoff,))
        # balance history backs the cost statistics: keep it for a year
        self.db.run("DELETE FROM metrics WHERE ts < ?", (time.time() - 365 * 86400,))
