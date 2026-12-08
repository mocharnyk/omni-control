# Smart symbol choice: skip symbols whose quoted spread for the planned size is much worse than
# the cheapest one, and spread groups over symbols with a cross-process "claims" directory so
# that not every group piles into the same (cheap) market at once.
import asyncio
import json
import os
import random
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from lib.logger import logger

from .execution import EntryQualityEstimator, evaluate_entry_quality
from .models import Side, TradingClient

CLAIMS_DIR_ENV = "DF_SYMBOL_CLAIMS_DIR"  # set by the dashboard; unset = no cross-group limit
COSTS_FILE_ENV = "DF_SYMBOL_COSTS_FILE"  # realized cost per symbol, written by the dashboard
COSTS_MAX_AGE = 3 * 3600  # older data is ignored (dashboard refreshes stats hourly)
WORKER_NAME_ENV = "DF_WORKER_NAME"
# bounds of the fills-vs-quote scale applied to symbols without realized data
MIN_FILL_RATIO, MAX_FILL_RATIO = Decimal("0.25"), Decimal(4)


async def symbol_spread(client: TradingClient, symbol: str, usd: Decimal) -> Decimal | None:
    """Round-trip spread in % for one side of `usd` notional (quote for that size), or None."""
    try:
        price = await client.get_price(symbol)
        lot = await client.get_lot_size(symbol)
        if price <= 0 or lot <= 0:
            return None
        qty = max(lot, (usd / price / lot).quantize(Decimal(1), rounding=ROUND_DOWN) * lot)
        legs: list[tuple[Side, Decimal]] = [("bid", qty), ("ask", qty)]
        if isinstance(client, EntryQualityEstimator):
            quality = await client.estimate_entry_quality(symbol, legs)
        else:
            quality = evaluate_entry_quality(await client.get_order_book(symbol), legs)
        return quality.entry_spread_pct
    except Exception as e:  # a failed quote only removes the symbol from the comparison
        logger.debug(f"{symbol} spread unavailable: {e}")
        return None


async def measure_spreads(
    client: TradingClient, symbols: Sequence[str], usd: Decimal
) -> dict[str, Decimal | None]:
    values = await asyncio.gather(*[symbol_spread(client, s, usd) for s in symbols])
    return dict(zip(symbols, values, strict=True))


def load_realized_costs(path: str | None = None, now: float | None = None) -> dict[str, Decimal]:
    """Realized $ paid vs mark per $10k of fills per symbol (last hours); {} when unavailable."""
    path = path or os.environ.get(COSTS_FILE_ENV)
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if (time.time() if now is None else now) - float(data["updated"]) > COSTS_MAX_AGE:
            return {}
        return {s: Decimal(str(v["per10k"])) for s, v in data["symbols"].items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def symbol_costs(
    spreads: dict[str, Decimal | None],
    realized: dict[str, Decimal],
    usual: dict[str, Decimal | None],
) -> dict[str, Decimal | None]:
    """Expected $ per $10k for each quoted symbol: the realized cost when known (quotes can look
    cheap while fills are not, e.g. silver), else the quoted spread (% of notional x 100) scaled
    by how fills compare with quotes on the symbols that have realized data (median ratio): on
    low caps fills cost about half the quote, and an unscaled quote kept every symbol without
    fills "1.5x dearer" forever, so only the first traded one was ever picked. A quote above the
    symbol's usual quote scales the cost up: a spike right now."""
    ratios = sorted(
        realized[s] / (q * 100)
        for s, q in spreads.items()
        if q is not None and q > 0 and s in realized and realized[s] > 0
    )
    fill_vs_quote = Decimal(1)
    if ratios:
        mid = len(ratios) // 2
        median = ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2
        fill_vs_quote = min(MAX_FILL_RATIO, max(MIN_FILL_RATIO, median))
    out: dict[str, Decimal | None] = {}
    for symbol, quote in spreads.items():
        if quote is None:
            out[symbol] = None
            continue
        base = realized.get(symbol, quote * 100 * fill_vs_quote)
        usual_quote = usual.get(symbol)
        spike = max(Decimal(1), quote / usual_quote) if usual_quote else Decimal(1)
        out[symbol] = base * spike
    return out


@dataclass(frozen=True)
class SmartChoice:
    symbols: list[str]
    allowed: list[str]  # within the spread ratio of the best one
    full: list[str]  # allowed, but already traded by max_per_symbol other groups
    fallback: bool  # no usable quotes: plain random choice


def choose_symbols(
    spreads: dict[str, Decimal | None],
    k: int,
    ratio: float,
    busy: Counter | None = None,
    max_per_symbol: int | None = None,
    rng: random.Random | None = None,
) -> SmartChoice:
    rng = rng or random.Random()
    busy = busy or Counter()
    symbols = list(spreads)
    known = {s: v for s, v in spreads.items() if v is not None}
    if len(known) < k:
        return SmartChoice(rng.sample(symbols, k), [], [], fallback=True)

    best = min(known.values())
    limit = best * Decimal(str(ratio))
    by_cost = sorted(known, key=lambda s: known[s])
    allowed = [s for s in by_cost if known[s] <= limit]

    def free(s: str) -> bool:
        return max_per_symbol is None or busy[s] < max_per_symbol

    full = [s for s in allowed if not free(s)]
    pool = [s for s in allowed if free(s)]
    if len(pool) >= k:
        return SmartChoice(rng.sample(pool, k), allowed, full, fallback=False)

    # not enough cheap free symbols: next cheapest free ones, then the cheap ones regardless
    extra = [s for s in by_cost if s not in pool and free(s)]
    picked = pool + extra[: k - len(pool)]
    if len(picked) < k:
        picked += [s for s in allowed if s not in picked][: k - len(picked)]
    if len(picked) < k:
        picked += [s for s in by_cost if s not in picked][: k - len(picked)]
    return SmartChoice(picked, allowed, full, fallback=False)


def format_choice(
    spreads: dict[str, Decimal | None],
    choice: SmartChoice,
    busy: Counter,
    costs: dict[str, Decimal | None] | None = None,
    realized: dict[str, Decimal] | None = None,
) -> str:
    """Without `costs`: quoted spreads. With `costs`: expected $/10k (`~` = from the quote,
    no realized data yet) and the quote in brackets."""
    values = costs if costs is not None else spreads
    parts = []
    for s, v in sorted(values.items(), key=lambda kv: (kv[1] is None, kv[1] or 0)):
        mark = "" if s in choice.allowed else " ✗"
        groups = f" [{busy[s]}]" if busy[s] else ""
        if v is None:
            parts.append(f"{s} n/a")
        elif costs is None:
            parts.append(f"{s} {v:.4f}%{groups}{mark}")
        else:
            est = "" if realized and s in realized else "~"
            quote = spreads.get(s)
            q = f" (q {quote:.4f}%)" if quote is not None else ""
            parts.append(f"{s} {est}${v:.2f}{q}{groups}{mark}")
    how = "random (no quotes)" if choice.fallback else "→ " + ", ".join(choice.symbols)
    return "Smart symbols: " + " · ".join(parts) + f" {how}"


def _pid_alive(pid: int) -> bool:
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SymbolClaims:
    """Which symbols other workers trade right now: one small JSON file per worker."""

    def __init__(self, root: Path, owner: str):
        self.root = root
        self.owner = owner
        self.path = root / f"{owner}.json"

    @classmethod
    def from_env(cls) -> "SymbolClaims | None":
        root = os.environ.get(CLAIMS_DIR_ENV)
        if not root:
            return None
        owner = os.environ.get(WORKER_NAME_ENV) or f"pid{os.getpid()}"
        path = Path(root)
        path.mkdir(parents=True, exist_ok=True)
        return cls(path, owner)

    @contextmanager
    def locked(self):
        """Serialize read-choose-claim between workers (best effort off POSIX)."""
        try:
            import fcntl
        except ImportError:
            yield
            return
        flock = getattr(fcntl, "flock", None)
        if flock is None:
            yield
            return
        with open(self.root / ".lock", "a+") as fp:
            flock(fp, getattr(fcntl, "LOCK_EX"))
            try:
                yield
            finally:
                flock(fp, getattr(fcntl, "LOCK_UN"))

    def busy(self) -> Counter:
        counts: Counter = Counter()
        now = time.time()
        for f in self.root.glob("*.json"):
            if f == self.path:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data["until"] < now or not _pid_alive(int(data["pid"])):
                    continue
                counts.update(dict.fromkeys(data["symbols"], 1))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return counts

    def claim(self, symbols: Sequence[str], until: float) -> None:
        tmp = self.path.with_suffix(".tmp")
        data = {"symbols": list(symbols), "until": until, "pid": os.getpid()}
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.path)

    def release(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
