# Trend skew page (2026-11-26, the operator's request): the lean every group holds right now and
# the history of closed leans, read from the workers' own log lines (engine: strategy/cycle.py):
#   entry  «Trend XAUS: +0.136% (30m vs 180m) → long $48.02 (0.01341 XAUS)» (or «→ flat, no skew»)
#   exit   «Trend skew result XAUS: long 0.01341 · trend +0.136% · move -0.478% · P/L -0.2296 · …»
# The open lean's P/L is indicative: its quantity × the sampled mark price move since entry (the
# engine's own result uses the trade's quote prices, so the final number differs by a little).
import re
from decimal import Decimal
from typing import Any

from .stats import day_label

_ENTRY = re.compile(
    r"^Trend (\S+): ([-+]?[0-9.]+)% \([^)]*\) → (long|short) \$([0-9.]+) \(([0-9.]+) "
)
_FLAT = re.compile(r"^Trend (\S+): .*→ flat")
_RESULT = re.compile(
    r"^Trend skew result (\S+): (long|short) ([0-9.]+) · trend ([-+]?[0-9.]+)% · "
    r"move ([-+]?[0-9.]+)% · P/L ([-+]?[0-9.]+)"
    r"(?: · best ([-+]?[0-9.]+)% @(\d+)m · worst ([-+]?[0-9.]+)% @(\d+)m)?"
)
OPEN_MAX_AGE = 4 * 3600  # a lean older than any trade (stopped mid-trade, no result line) is stale
PRICE_SLACK = 180  # the entry price sample may be up to this far from the entry


def _num(v: str | None) -> float | None:
    return None if v is None else float(v)


def _price_at(series: list[tuple[float, Decimal]], at: float) -> Decimal | None:
    """The sampled price nearest to `at` (within PRICE_SLACK)."""
    best = min(series, key=lambda r: abs(r[0] - at), default=None)
    return best[1] if best and abs(best[0] - at) <= PRICE_SLACK else None


def skew_report(
    events: list[dict[str, Any]],
    prices: dict[str, list[tuple[float, Decimal]]],
    holdings: dict[tuple[str, str], dict[str, float]],
    now: float,
    since: float = 0.0,
) -> dict[str, Any]:
    """`events`: the workers' «Trend …» lines (ts, worker, message) in time order; `holdings`:
    {(group, symbol): {"long": $, "short": $}} of the open positions. Returns the open leans and
    the closed ones since `since` (newest first)."""
    pending: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    for e in events:
        worker, msg, ts = e["worker"], e["message"], float(e["ts"])
        if not worker:
            continue
        if m := _RESULT.match(msg):
            entry = pending.pop(worker, None)
            if entry and entry["symbol"] != m.group(1):
                entry = None
            if ts < since:
                continue
            trades.append(
                {
                    "ts": ts,
                    "day": day_label(ts),
                    "group": worker,
                    "symbol": m.group(1),
                    "lean": m.group(2),
                    "qty": float(m.group(3)),
                    "usd": entry["usd"] if entry else None,
                    "opened_at": entry["opened_at"] if entry else None,
                    "trend": float(m.group(4)),
                    "move": float(m.group(5)),
                    "pnl": float(m.group(6)),
                    "best": _num(m.group(7)),
                    "best_min": _num(m.group(8)),
                    "worst": _num(m.group(9)),
                    "worst_min": _num(m.group(10)),
                }
            )
        elif m := _ENTRY.match(msg):
            pending[worker] = {
                "symbol": m.group(1),
                "trend": float(m.group(2)),
                "lean": m.group(3),
                "usd": float(m.group(4)),
                "qty": float(m.group(5)),
                "opened_at": ts,
            }
        elif _FLAT.match(msg):
            pending.pop(worker, None)

    open_: list[dict[str, Any]] = []
    for group, p in sorted(pending.items()):
        held = holdings.get((group, p["symbol"]))
        if not held or now - p["opened_at"] > OPEN_MAX_AGE:
            continue
        series = prices.get(p["symbol"]) or []
        entry = _price_at(series, p["opened_at"])
        last = series[-1][1] if series else None
        move = pnl = None
        if entry and last:
            sign = 1 if p["lean"] == "long" else -1
            move = float((last / entry - 1) * 100)
            pnl = sign * p["qty"] * float(last - entry)
        open_.append(
            {
                "group": group,
                **p,
                "entry_price": float(entry) if entry else None,
                "price": float(last) if last else None,
                "move": move,
                "pnl": pnl,
                "long": held.get("long", 0.0),
                "short": held.get("short", 0.0),
            }
        )
    trades.sort(key=lambda t: t["ts"], reverse=True)
    return {"now": now, "open": open_, "trades": trades}
