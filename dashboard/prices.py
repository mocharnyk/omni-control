# Mark price of every symbol of every profile, sampled once a minute into a JSON file the workers
# read for the trend skew (engine: strategy/trend.py, env DF_PRICES_FILE). Read-only quotes through
# one account; kept for a day and reloaded after a restart.
import asyncio
import json
import os
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from .events import EventBus
from .omni import OmniGateway
from .store import Store

PRICES_FILE = "prices.json"
SAMPLE_EVERY = 60.0
KEEP_SEC = 25 * 3600  # a little over a day: the trend 24h filter needs the price 24h ago


class PriceSampler:
    def __init__(self, store: Store, gateway: OmniGateway, bus: EventBus, path: Path):
        self.store, self.gateway, self.bus, self.path = store, gateway, bus, path
        self.prices: dict[str, list[tuple[float, str]]] = defaultdict(list)
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for symbol, rows in data.get("prices", {}).items():
                self.prices[symbol] = [(float(ts), str(p)) for ts, p in rows]
        except (OSError, ValueError):
            pass

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="prices")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.sample()
                self.last_error = None
            except Exception as e:
                self.last_error = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
            await asyncio.sleep(SAMPLE_EVERY)

    def symbols(self) -> list[str]:
        profiles = self.store.current_version()["profiles"]
        return sorted({s for values in profiles.values() for s in values.get("symbols") or []})

    async def sample(self) -> None:
        price = getattr(self.gateway, "price", None)
        accounts = [a for a in self.store.list_accounts() if a["enabled"] and a["registered"]]
        if price is None or not accounts:
            return
        secrets = self.store.account_secrets(accounts[0]["id"])
        self.bus.add_secret(secrets.proxy)
        now = time.time()
        for symbol in self.symbols():
            p: Decimal | None = await asyncio.wait_for(price(secrets, symbol), timeout=30)
            if p is not None:
                self.prices[symbol].append((now, str(p)))
        for symbol in list(self.prices):
            self.prices[symbol] = [r for r in self.prices[symbol] if r[0] >= now - KEEP_SEC]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"updated_at": now, "prices": self.prices}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)
