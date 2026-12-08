# Trend skew (2026-11-04, the operator's idea): a small directional lean on top of the hedge.
# The dashboard samples every symbol's mark price once a minute into DF_PRICES_FILE; at entry the
# worker compares the last `fast` minutes' average with the last `slow` minutes': above the
# threshold the side against the trend is cut by the symbol's skew (`trend_skew_by_symbol`, else
# `trend_skew_usd`): the group leans with the trend, otherwise the trade stays exactly hedged. The skew's own P/L is logged per trade.
import json
import os
import time
from decimal import Decimal

from lib.logger import logger

from .models import Side

PRICES_FILE_ENV = "DF_PRICES_FILE"
MAX_AGE_SEC = 300  # an older file (sampler stopped) gives no trend
MIN_COVERAGE = 0.8  # the slow window must be this well covered by samples


def load_prices(path: str | None = None) -> dict[str, list[tuple[float, Decimal]]]:
    """{symbol: [(ts, price), ...]} from the dashboard's sampler; {} when missing or stale."""
    path = path or os.environ.get(PRICES_FILE_ENV)
    if not path:
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        if time.time() - float(data.get("updated_at", 0)) > MAX_AGE_SEC:
            return {}
        return {
            s: [(float(ts), Decimal(str(p))) for ts, p in rows]
            for s, rows in data.get("prices", {}).items()
        }
    except Exception as e:
        logger.debug(f"Trend prices unavailable: {e}")
        return {}


def trend_pct(
    series: list[tuple[float, Decimal]], now: float, fast_sec: int, slow_sec: int
) -> Decimal | None:
    """(average of the last fast_sec / average of the last slow_sec - 1) x 100; None without
    enough history."""
    slow = [p for ts, p in series if now - slow_sec <= ts <= now]
    fast = [p for ts, p in series if now - fast_sec <= ts <= now]
    first = min((ts for ts, _ in series if ts >= now - slow_sec), default=None)
    if not fast or not slow or first is None or now - first < slow_sec * MIN_COVERAGE:
        return None
    slow_avg = sum(slow, Decimal(0)) / len(slow)
    fast_avg = sum(fast, Decimal(0)) / len(fast)
    return (fast_avg / slow_avg - 1) * 100


DAY_SEC = 24 * 3600
DAY_PRICE_TOLERANCE = 15 * 60  # the "24h ago" sample may be this far from exactly 24h ago


def day_trend(
    series: list[tuple[float, Decimal]], now: float, slow_sec: int
) -> tuple[Decimal, Decimal] | None:
    """(slow-window average vs 24h average, last price vs 24h ago), both in %; None without a day
    of samples (the sampler keeps a little over 24h)."""
    day = [(ts, p) for ts, p in series if now - DAY_SEC - DAY_PRICE_TOLERANCE <= ts <= now]
    if not day:
        return None
    then_ts, then = min(day, key=lambda r: abs(r[0] - (now - DAY_SEC)))
    if abs(then_ts - (now - DAY_SEC)) > DAY_PRICE_TOLERANCE:
        return None
    in_day = [p for ts, p in day if ts >= now - DAY_SEC]
    slow = [p for ts, p in day if ts >= now - slow_sec]
    if not slow or len(in_day) < DAY_SEC / 60 * MIN_COVERAGE:
        return None
    slow_avg = sum(slow, Decimal(0)) / len(slow)
    day_avg = sum(in_day, Decimal(0)) / len(in_day)
    last = max(day)[1]
    return (slow_avg / day_avg - 1) * 100, (last / then - 1) * 100


def day_agrees(side: Side, day: tuple[Decimal, Decimal] | None) -> bool:
    """True when both day measures point the way of `side` (bid = up); no data = False."""
    if day is None:
        return False
    up = side == "bid"
    return all((v > 0) == up and v != 0 for v in day)


def trend_side(pct: Decimal | None, min_pct: float) -> Side | None:
    """Side to lean to: bid (long) for an up trend, ask for a down trend, None when flat."""
    if pct is None or abs(pct) < Decimal(str(min_pct)):
        return None
    return "bid" if pct > 0 else "ask"
