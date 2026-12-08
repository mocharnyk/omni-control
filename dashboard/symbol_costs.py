# Realized execution cost per symbol (fill price vs mark) over the last hours, written after every
# stats refresh to a JSON file the workers read for the smart symbol choice
# (engine: strategy/smart_symbols.load_realized_costs, env DF_SYMBOL_COSTS_FILE).
import json
import os
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

COSTS_FILE = "symbol-costs.json"
WINDOW_HOURS = 24
FALLBACK_HOURS = 7 * 24  # symbols traded too little in the last day (e.g. the 9th group's pick)
MIN_VOLUME = 20_000  # USD of fills in the window before a symbol's realized cost is trusted


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def realized_costs(
    history: dict[str, dict[str, Any]], *, since: float, min_volume: float = MIN_VOLUME
) -> dict[str, dict[str, float]]:
    """{symbol: {per10k, volume, fills}}: USD paid against the mark per $10k of fills."""
    volume: dict[str, Decimal] = defaultdict(Decimal)
    cost: dict[str, Decimal] = defaultdict(Decimal)
    fills: dict[str, int] = defaultdict(int)
    for h in history.values():
        for t in h.get("trades", []):
            if t.get("status") != "confirmed" or not t.get("mark_price"):
                continue
            if _ts(t["created_at"]) < since:
                continue
            symbol = (t.get("instrument") or {}).get("underlying")
            if not symbol:
                continue
            price, mark = Decimal(str(t["price"])), Decimal(str(t["mark_price"]))
            qty = abs(Decimal(str(t["qty"])))
            paid = (price - mark) * qty if t.get("side") == "buy" else (mark - price) * qty
            volume[symbol] += price * qty
            cost[symbol] += paid
            fills[symbol] += 1
    return {
        s: {
            "per10k": round(float(cost[s] / volume[s] * 10_000), 4),
            "volume": round(float(volume[s]), 2),
            "fills": fills[s],
        }
        for s in volume
        if volume[s] >= min_volume and volume[s] > 0
    }


def write_symbol_costs(
    history: dict[str, dict[str, Any]],
    path: Path,
    *,
    window_hours: int = WINDOW_HOURS,
    now: float | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else now
    symbols = realized_costs(history, since=now - window_hours * 3600)
    for symbol, row in realized_costs(history, since=now - FALLBACK_HOURS * 3600).items():
        if symbol not in symbols:  # better a week of real fills than a quote
            symbols[symbol] = {**row, "window_hours": FALLBACK_HOURS}
    data = {"updated": now, "window_hours": window_hours, "symbols": symbols}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return data
