# Traded volume and cost per day / week, one rule everywhere (Stats page, tests, Telegram summary):
# - cost = Omni's own ledger: realized_pnl + funding transfers ("burn"), booked when a position
#   closes. Exact to the cent: over whole days it matched the balances to the cent (2-4.11).
# - completeness (2026-11-05): histories load account by account, so a fresh close may be loaded
#   for one leg and not yet for the other (a summary showed -$0.86 cost for an hour of losing
#   trades). Omni books every leg of a close at the same moment, so a group counts only up to its
#   latest close that every member's history already has (complete_until); a trade still open
#   after it (entry fills, no close yet) waits for its close. Balance samples are not used for cost.
# - after a close the monitor asks for the group's histories at once (request_accounts), so a
#   closed trade shows up in a minute or two instead of at the next hourly refresh.
import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from datetime import time as time_of_day
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .events import EventBus
from .omni import OmniGateway
from .store import Store

PNL_TRANSFER_TYPES = ("funding", "realized_pnl")
FLOW_FEE_TYPES = ("deposit", "withdrawal")
# Points forecast (fit 2026-11-24 on 329 account-weeks, cross-validated by account): Omni's weekly
# points follow the spread every fill pays against the mark price ((price - mark) x qty, both legs
# of a hedge), not the volume: in W47 the cost per $10k halved and so did the points per $1M.
# Spread on perpetuals (crypto) earned ~0.72 of what swaps (indices, metals) earned per $; holding
# time, trade count, active days and own PnL added nothing measurable.
FORECAST_WEEKS = 4  # points per $ of spread: mean of the last N awarded weeks before the week
PERP_EFFICIENCY = 0.72  # perp spread vs swap spread until the history holds enough perp spread
MIN_PERP_SPREAD = 50.0  # $ of perp spread in awarded weeks needed to measure the efficiency
SPREAD_QUANT = Decimal("0.000001")
REFRESH_EVERY = 3600
ROWS_CACHE_SEC = 300
CLOSE_FETCH_DELAY = 30  # after a close: every leg's realized pnl is booked by then
CLOSE_LOOP_SEC = 10
MIN_MANUAL_REFRESH = 60
HISTORY_TIMEOUT = 600


_SKEW_PNL = re.compile(r"P/L ([-+]?[0-9.]+)")


def _week_label(dt: datetime) -> str:
    from clients.omni import OmniClient

    return OmniClient.to_week_label(dt)


# Trading day (2026-11-05): from the daily break to the daily break, 23:30 to 23:30 Central
# European time (the indices / metals break is 23:00-00:00 and every trade ends before it, so the
# farm is flat then); was the UTC day (01:00-01:00 CET), which cut the night session in two.
DAY_TZ = ZoneInfo("Europe/Berlin")
DAY_END = time_of_day(23, 30)


def _day_label(dt: datetime) -> str:
    """The trading day a moment belongs to: the date of the 23:30 that ends it."""
    local = dt.astimezone(DAY_TZ)
    return (local.date() + timedelta(days=1 if local.time() >= DAY_END else 0)).isoformat()


def day_label(at: float) -> str:
    return _day_label(datetime.fromtimestamp(at, UTC))


def day_start(at: float) -> float:
    """Start (the previous 23:30) of the trading day that contains `at`."""
    local = datetime.fromtimestamp(at, DAY_TZ)
    end_today = datetime.combine(local.date(), DAY_END, DAY_TZ)
    return (end_today if local >= end_today else end_today - timedelta(days=1)).timestamp()


def _dt(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


WEEK_SEC = 7 * 86400
FOREIGN_WEEK_SHARE = Decimal("0.05")


def _ts(value: Any) -> float:
    d = _dt(value)
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp()


def since_added(history: dict[str, Any], added: float | None) -> dict[str, Any]:
    """An account's activity from the moment it was added to the dashboard: imported accounts
    may carry a previous owner's trades and points. A points week (awarded as one number) is
    kept only when the volume traded before `added` inside that week is at most
    FOREIGN_WEEK_SHARE of the week's volume (a couple of small test trades before adding do not
    cost the farm the whole week; m79/m83, W46)."""
    if not added:
        return history
    trades = history.get("trades", [])

    def clean_week(p: dict[str, Any]) -> bool:
        start = _ts(p["start_window"])
        if start + WEEK_SEC <= added:
            return False
        before = total = Decimal(0)
        for t in trades:
            at = _ts(t["created_at"])
            if start <= at < start + WEEK_SEC:
                v = abs(Decimal(str(t.get("price", 0))) * Decimal(str(t.get("qty", 0))))
                total += v
                before += v if at < added else 0
        return before <= total * FOREIGN_WEEK_SHARE

    return {
        **history,
        "trades": [t for t in trades if _ts(t["created_at"]) >= added],
        "transfers": [t for t in history.get("transfers", []) if _ts(t["created_at"]) >= added],
        "points": [p for p in history.get("points", []) if clean_week(p)],
    }


def before_added(history: dict[str, Any], added: float | None) -> dict[str, Any] | None:
    """What an account did before it was added to the dashboard (the «Пре-фарм» tab, asked
    2026-12-04): the trades / transfers / points weeks since_added() leaves out. None if nothing."""
    if not added:
        return None
    kept = {_ts(p["start_window"]) for p in since_added(history, added)["points"]}
    weeks = [
        {"period": _week_label(_dt(p["start_window"])), "points": str(p["total_points"])}
        for p in history.get("points", [])
        if _ts(p["start_window"]) not in kept and Decimal(str(p["total_points"])) > 0
    ]
    trades = [
        t
        for t in history.get("trades", [])
        if t.get("status") == "confirmed" and _ts(t["created_at"]) < added
    ]
    pnl = funding = fees = Decimal(0)
    for t in history.get("transfers", []):
        if t.get("status") != "confirmed" or _ts(t["created_at"]) >= added:
            continue
        kind, qty = t.get("transfer_type"), Decimal(str(t["qty"]))
        if kind == "realized_pnl":
            pnl += qty
        elif kind == "funding":
            funding += qty
        elif kind == "fee":
            fees += qty
    if not trades and not weeks:
        return None
    points = sum((Decimal(w["points"]) for w in weeks), Decimal(0))
    return {
        "first_trade": min((_ts(t["created_at"]) for t in trades), default=None),
        "added": added,
        "fills": len(trades),
        "volume": str(
            sum(
                (abs(Decimal(str(t["price"])) * Decimal(str(t["qty"]))) for t in trades), Decimal(0)
            )
        ),
        "realized_pnl": str(pnl),
        "funding": str(funding),
        "fees": str(fees),
        "cost": str(-(pnl + funding + fees)),  # negative = earned
        "points": str(points),
        "weeks": sorted(weeks, key=lambda w: w["period"]),
    }


def fill_spread(t: dict[str, Any]) -> tuple[str, Decimal]:
    """("swap" | "perp", spread the fill paid against the mark price); a fill better than the mark
    pays a negative spread. Swaps are Omni's TradFi instruments (indices, metals)."""
    inst = t.get("instrument")
    kind = "swap" if isinstance(inst, dict) and inst.get("instrument_type") == "swap" else "perp"
    mark = t.get("mark_price")
    if mark in (None, "", "None"):
        return kind, Decimal(0)
    qty = Decimal(str(t["qty"]))
    side = t.get("side")
    sign = 1 if side == "buy" else -1 if side == "sell" else (1 if qty >= 0 else -1)
    return kind, sign * (Decimal(str(t["price"])) - Decimal(str(mark))) * abs(qty)


def _week_no(label: str) -> int:
    m = re.match(r"W(\d+)", label)
    return int(m.group(1)) if m else -1


def _perp_efficiency(weeks: list[list[tuple[float, float, float]]]) -> float:
    """Points per $ of perp spread relative to swap spread: least squares over account-weeks
    (points, swap spread, perp spread), each week's points scaled by that week's points per $ of
    spread (weeks differ by ~±10 %)."""
    sss = ssp = spp = ssz = spz = perp = 0.0
    for rows in weeks:
        spread = sum(s + p for _, s, p in rows)
        pts = sum(x for x, _, _ in rows)
        if spread <= 0 or pts <= 0:
            continue
        rate = pts / spread
        for x, s, p in rows:
            z = x / rate
            sss, ssp, spp, ssz, spz = (
                sss + s * s,
                ssp + s * p,
                spp + p * p,
                ssz + s * z,
                spz + p * z,
            )
            perp += p
    det = sss * spp - ssp * ssp
    if perp < MIN_PERP_SPREAD or det <= 0:
        return PERP_EFFICIENCY
    swap_coef = (ssz * spp - spz * ssp) / det
    perp_coef = (spz * sss - ssz * ssp) / det
    if swap_coef <= 0 or perp_coef <= 0:
        return PERP_EFFICIENCY
    return min(1.5, max(0.3, perp_coef / swap_coef))


def _forecast_rate(
    weeks: list[list[tuple[float, float, float]]],
) -> tuple[float, float, float, float] | None:
    """(perp efficiency, mean / lowest / highest points per $ of spread over the last
    FORECAST_WEEKS weeks) from awarded weeks, oldest first."""
    k = _perp_efficiency(weeks)
    rates = []
    for rows in weeks[-FORECAST_WEEKS:]:
        base = sum(s + k * p for _, s, p in rows)
        if base > 0:
            rates.append(sum(x for x, _, _ in rows) / base)
    if not rates:
        return None
    return k, sum(rates) / len(rates), min(rates), max(rates)


def points_forecast(week_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expected points of every (week, account, segment) row: its spread (perp spread weighted by
    its efficiency) x the points Omni gave per $ of spread in the FORECAST_WEEKS awarded weeks
    before that week, so an awarded week shows what was expected before Omni awarded it. lo / hi:
    the same spread at the lowest / highest of those weeks. Needs two awarded weeks before."""
    per_account: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for r in week_rows:
        a = per_account[(r["period"], r["account"])]
        a[0] += float(r.get("points") or 0)
        a[1] += float(r.get("spread_swap") or 0)
        a[2] += float(r.get("spread_perp") or 0)
    paid: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for (week, _), (pts, s, p) in per_account.items():
        if pts > 0:  # an account without points that week (or not loaded yet) tells nothing
            paid[week].append((pts, s, p))
    awarded = sorted(paid, key=_week_no)
    rates: dict[str, tuple[float, float, float, float] | None] = {}
    out = []
    for r in week_rows:
        week = r["period"]
        if week not in rates:
            before = [paid[w] for w in awarded if _week_no(w) < _week_no(week)]
            rates[week] = _forecast_rate(before) if len(before) >= 2 else None
        fc = rates[week]
        if fc is None:
            continue
        k, rate, lo, hi = fc
        base = float(r.get("spread_swap") or 0) + k * float(r.get("spread_perp") or 0)
        if base:
            out.append(
                {
                    "period": week,
                    "account": r["account"],
                    "segment": r.get("segment", "main"),
                    "expected": f"{rate * base:.6f}",
                    "lo": f"{lo * base:.6f}",
                    "hi": f"{hi * base:.6f}",
                }
            )
    return out


def window_totals(
    history: dict[str, dict[str, Any]],
    accounts: list[str],
    start: float,
    end: float = float("inf"),
) -> dict[str, Any]:
    """What `accounts` did in [start, end) (a strategy test window): volume, fills, closed-positions
    cost (burn) and deposit / withdrawal fees, the same rules as aggregate()."""
    vol = burn = fees = Decimal(0)
    fills = 0
    for account in accounts:
        h = history.get(account, {})
        for t in h.get("trades", []):
            if t.get("status") == "confirmed" and start <= _ts(t["created_at"]) < end:
                vol += abs(Decimal(str(t["price"])) * Decimal(str(t["qty"])))
                fills += 1
        for t in h.get("transfers", []):
            if t.get("status") != "confirmed" or not start <= _ts(t["created_at"]) < end:
                continue
            kind = t.get("transfer_type")
            if kind == "fee" and t.get("fee_type") in FLOW_FEE_TYPES:
                fees -= Decimal(str(t["qty"]))
            elif kind in PNL_TRANSFER_TYPES:
                burn -= Decimal(str(t["qty"]))
    return {"volume": str(vol), "fills": fills, "burn": str(burn), "move_fees": str(fees)}


def aggregate(
    history: dict[str, dict[str, Any]],
    period: str,
    test_since: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Rows per (period, account, segment): trades, volume, pnl, burn, points (weeks only), spread
    paid against the mark on swaps / perps (fill_spread; what points_forecast() works from).

    segment: "test" for what an account in a strategy-test group did since that test started
    (test_since[account]), "main" for everything else, so resetting a test moves its history
    back to the main figures instead of losing it. Omni awards points per week, not per trade: a
    week's points go to the segment with the larger volume of that account in that week."""
    label: Callable[[datetime], str] = _day_label if period == "day" else _week_label
    since = test_since or {}
    Key = tuple[str, str, str]
    cnt: dict[Key, int] = defaultdict(int)
    vol: dict[Key, Decimal] = defaultdict(Decimal)
    pnl: dict[Key, Decimal] = defaultdict(Decimal)
    fees: dict[Key, Decimal] = defaultdict(Decimal)  # Omni fees on deposits / withdrawals
    # spread paid against the mark, swaps / perps apart: what Omni's points follow
    spread: dict[str, dict[Key, Decimal]] = {
        "swap": defaultdict(Decimal),
        "perp": defaultdict(Decimal),
    }
    pts: dict[Key, Decimal] = {}

    def seg(account: str, when: Any) -> str:
        start = since.get(account)
        return "test" if start is not None and _ts(when) >= start else "main"

    for account, h in history.items():
        for t in h.get("trades", []):
            if t.get("status") != "confirmed":
                continue
            key = (label(_dt(t["created_at"])), account, seg(account, t["created_at"]))
            vol[key] += abs(Decimal(str(t["price"])) * Decimal(str(t["qty"])))
            cnt[key] += 1
            kind, paid = fill_spread(t)
            spread[kind][key] += paid
        for t in h.get("transfers", []):
            if t.get("status") != "confirmed":
                continue
            kind = t.get("transfer_type")
            if kind == "fee" and t.get("fee_type") in FLOW_FEE_TYPES:
                key = (label(_dt(t["created_at"])), account, seg(account, t["created_at"]))
                fees[key] += Decimal(str(t["qty"]))
                continue
            if kind not in PNL_TRANSFER_TYPES:
                continue
            key = (label(_dt(t["created_at"])), account, seg(account, t["created_at"]))
            pnl[key] += Decimal(str(t["qty"]))
        if period == "week":
            for p in h.get("points", []):
                week = label(_dt(p["start_window"]))
                test_vol = vol.get((week, account, "test"), Decimal(0))
                main_vol = vol.get((week, account, "main"), Decimal(0))
                s = "test" if test_vol > main_vol else "main"
                pts[(week, account, s)] = Decimal(str(p["total_points"]))

    rows = []
    for key in sorted(set(cnt) | set(vol) | set(pnl) | set(pts) | set(fees)):
        p = pnl.get(key, Decimal(0))
        rows.append(
            {
                "period": key[0],
                "account": key[1],
                "segment": key[2],
                "trades": cnt.get(key, 0),
                "volume": str(vol.get(key, Decimal(0))),
                "pnl": str(p),
                "burn": str(-p),
                # moving money in / out of Omni (rebalance): shown apart, counted in the total spent
                "move_fees": str(-fees.get(key, Decimal(0))),
                "points": str(pts[key]) if key in pts else None,
                "spread_swap": str(spread["swap"].get(key, Decimal(0)).quantize(SPREAD_QUANT)),
                "spread_perp": str(spread["perp"].get(key, Decimal(0)).quantize(SPREAD_QUANT)),
            }
        )
    return rows


def external_flows(transfers: list[dict[str, Any]]) -> list[tuple[float, Decimal]]:
    """(timestamp, amount) of money moved in/out by the operator: deposits, withdrawals, their fees."""
    out = []
    for t in transfers:
        if t.get("status") != "confirmed":
            continue
        kind = t.get("transfer_type")
        qty = Decimal(str(t.get("qty", 0)))
        if kind == "deposit":
            amount = abs(qty)
        elif kind == "withdrawal":
            amount = -abs(qty)
        elif kind == "fee" and t.get("fee_type") in FLOW_FEE_TYPES:
            amount = qty
        else:
            continue
        out.append((_dt(t["created_at"]).timestamp(), amount))
    return out


def one_mark_upnl_error(accounts: list[dict[str, Any]]) -> Decimal:
    """uPnL as synced minus uPnL of the same positions at one mark per symbol (the latest synced).

    Accounts sync one by one, minutes apart: the two legs of a hedge are valued at different
    prices, so the summed balances jump by +-$5-10 on ~$64k open (03.11 16:08-16:20) without a
    trade. At one mark the legs cancel; subtracting this error from the balances removes the jump.
    """
    mark: dict[str, Decimal] = {}
    for a in sorted(accounts, key=lambda a: a.get("last_sync") or 0):
        for p in a.get("positions") or []:
            if p.get("mark_price") is not None:
                mark[p["symbol"]] = Decimal(str(p["mark_price"]))
    synced = one = Decimal(0)
    for a in accounts:
        if not a.get("positions"):
            continue
        synced += Decimal(str(a.get("unrealized_pnl") or 0))
        for p in a["positions"]:
            sign = 1 if p["side"] == "long" else -1
            entry = Decimal(str(p["entry_price"]))
            one += sign * Decimal(str(p["size"])) * (mark.get(p["symbol"], entry) - entry)
    return synced - one


CLOSE_SLACK_SEC = 30  # a close's last fills land a moment before its realized pnl transfer


def complete_until(
    groups: dict[str, list[str]], history: dict[str, dict[str, Any]]
) -> dict[str, float]:
    """Per account: the moment up to which its results are complete (see the module comment)."""
    out: dict[str, float] = {}
    for members in groups.values():
        loaded_by = [n for n in members if n in history]
        if not loaded_by:
            continue
        loaded = min(float(history[n].get("synced_at") or 0) for n in loaded_by)
        closes = [
            ts
            for n in loaded_by
            for t in history[n].get("transfers", [])
            if t.get("status") == "confirmed"
            and t.get("transfer_type") == "realized_pnl"
            and (ts := _ts(t["created_at"])) <= loaded
        ]
        last = max(closes, default=None)
        after = last + CLOSE_SLACK_SEC if last is not None else float("-inf")
        still_open = any(
            after < _ts(t["created_at"]) <= loaded
            for n in loaded_by
            for t in history[n].get("trades", [])
            if t.get("status") == "confirmed"
        )
        cut = (after if last is not None else 0.0) if still_open else loaded
        for n in loaded_by:
            out[n] = cut
    return out


def cut_history(
    history: dict[str, dict[str, Any]], until: dict[str, float]
) -> dict[str, dict[str, Any]]:
    """Each account's trades and transfers up to its complete_until() moment (points untouched)."""
    out = {}
    for name, h in history.items():
        end = until.get(name, float("inf"))
        out[name] = {
            **h,
            "trades": [t for t in h.get("trades", []) if _ts(t["created_at"]) <= end],
            "transfers": [t for t in h.get("transfers", []) if _ts(t["created_at"]) <= end],
        }
    return out


DELTA_LAG_SEC = 180  # a worker logs its trade's Δ seconds after the close (balances settle)


def worker_deltas(
    db: Any,
    start: float,
    complete: dict[str, float],
    groups: dict[str, list[str]],
    end: float = float("inf"),
) -> tuple[Decimal, int]:
    """Cost by the workers' own "Δ" lines (balance before vs after each trade) for the trades
    the ledger figure already covers: an independent check of it. (cost, trades)"""
    import re

    cost, n = Decimal(0), 0
    for r in db.all(
        "SELECT ts, worker, message FROM events WHERE ts >= ? AND message LIKE 'Δ %'", (start,)
    ):
        members = groups.get(r["worker"] or "", [])
        until = complete.get(members[0]) if members else None
        m = re.match(r"Δ ([-+]?[0-9.]+)", r["message"])
        if until is None or m is None or r["ts"] > min(until + DELTA_LAG_SEC, end):
            continue
        cost -= Decimal(m.group(1))
        n += 1
    return cost, n


def check_line(burn: float, check: tuple[Decimal, int]) -> str:
    """Summary line: the ledger cost next to the workers' Δ sum; Δ lines are rounded to cents."""
    deltas, n = float(check[0]), check[1]
    diff = burn - deltas
    line = f"Звірка з Δ воркерів ({n} угод): ${deltas:,.2f}"
    if abs(diff) <= 0.25 + 0.005 * n:
        return line + " ✓"
    return line + f" ⚠ різниця ${diff:+,.2f} (ручні закриття або ще не завантажені дані)"


class StatsService:
    def __init__(self, store: Store, gateway: OmniGateway, bus: EventBus, *, enabled: bool = True):
        self.store = store
        self.gateway = gateway
        self.bus = bus
        self.enabled = enabled
        self.history: dict[str, dict[str, Any]] = {}
        # what every report uses: history cut at each group's last complete close
        self.view: dict[str, dict[str, Any]] = {}
        self.complete: dict[str, float] = {}  # account -> complete_until()
        self._due: dict[int, float] = {}  # account id -> when to load its history (after a close)
        self._close_task: asyncio.Task | None = None
        self.errors: dict[str, str] = {}
        self.updated_at: float | None = None
        self.prefarm: dict[str, dict[str, Any] | None] = {}  # before_added() per account
        self.refreshing = False
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.on_refreshed: Callable[[], Any] | None = None  # e.g. the weekly points report
        # period -> (built at, history version it was built from, rows)
        self._rows_cache: dict[
            str,
            tuple[float, tuple[float | None, tuple[tuple[str, float], ...]], list[dict[str, Any]]],
        ] = {}

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="stats")
            self._close_task = asyncio.create_task(self._close_loop(), name="stats-closes")

    async def stop(self) -> None:
        for task in (self._task, self._close_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = self._close_task = None

    async def _loop(self) -> None:
        await asyncio.sleep(60)
        # the first one after a start syncs every account (only new records are fetched): the
        # loads planned after closes were lost with the restart, and a history synced < 1 h ago
        # was otherwise kept, cutting each regrouped group at its stalest member (24.11: $23 of $79)
        force = True
        while True:
            try:
                await self.refresh(force=force)
                force = False
            except Exception:
                pass
            await asyncio.sleep(REFRESH_EVERY)

    def request_refresh(self) -> bool:
        """Manual refresh from the UI; returns False when one ran less than a minute ago."""
        if self.refreshing or (
            self.updated_at and time.time() - self.updated_at < MIN_MANUAL_REFRESH
        ):
            return False
        asyncio.create_task(self.refresh(force=True), name="stats-refresh")
        return True

    async def refresh(self, *, force: bool = False) -> None:
        async with self._lock:
            self.refreshing = True
            self.bus.notify("stats")
            try:
                accounts = [a for a in self.store.list_accounts() if a["registered"] is not False]
                # filled aside and swapped in at the end: reports never mix freshly loaded
                # accounts with missing ones (after a restart every figure was off for minutes)
                history = dict(self.history)
                for i, acc in enumerate(accounts):
                    if i:
                        await asyncio.sleep(2)  # sequential and slow on purpose: Omni rate limits
                    try:
                        secrets = self.store.account_secrets(acc["id"])
                        self.bus.add_secret(secrets.proxy)
                        asked = time.time()
                        raw = await asyncio.wait_for(
                            self.gateway.history(secrets, ttl=0 if force else REFRESH_EVERY),
                            timeout=HISTORY_TIMEOUT,
                        )
                        raw.setdefault("synced_at", asked)
                        history[acc["name"]] = since_added(raw, acc.get("created_at"))
                        self.prefarm[acc["name"]] = before_added(raw, acc.get("created_at"))
                        self.errors.pop(acc["name"], None)
                    except Exception as e:
                        self.errors[acc["name"]] = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
                known = {a["name"] for a in self.store.list_accounts()}
                self.history = {k: v for k, v in history.items() if k in known}
                self._rebuild_view()
                if self.on_refreshed:
                    try:
                        self.on_refreshed()
                    except Exception as e:
                        self.errors["points report"] = self.bus.clean(f"{type(e).__name__}: {e}")[
                            :300
                        ]
            finally:
                self.refreshing = False
                self.bus.notify("stats")

    def groups(self) -> dict[str, list[str]]:
        """Group -> member names; an account outside any group is its own group."""
        accounts = self.store.list_accounts()
        out = {g["name"]: [m["name"] for m in g["accounts"]] for g in self.store.list_groups()}
        grouped = {n for members in out.values() for n in members}
        out.update({a["name"]: [a["name"]] for a in accounts if a["name"] not in grouped})
        return out

    def _rebuild_view(self) -> None:
        self.complete = complete_until(self.groups(), self.history)
        self.view = cut_history(self.history, self.complete)
        self.updated_at = time.time()

    def request_accounts(self, account_id: int, delay: float = CLOSE_FETCH_DELAY) -> None:
        """An account just closed its positions: load its group's histories soon (one fetch per
        account even when every leg reports the close)."""
        acc = self.store.get_account(account_id)
        members = [account_id]
        if acc.get("group_id"):
            members = [
                m["id"]
                for g in self.store.list_groups()
                if g["id"] == acc["group_id"]
                for m in g["accounts"]
            ]
        due = time.time() + delay
        for i in members:
            self._due.setdefault(i, due)

    async def _close_loop(self) -> None:
        while True:
            await asyncio.sleep(CLOSE_LOOP_SEC)
            ready = [i for i, due in self._due.items() if due <= time.time()]
            if not ready or self.refreshing:
                continue
            try:
                await self.load_accounts(ready)
            except Exception as e:
                self.errors["closes"] = self.bus.clean(f"{type(e).__name__}: {e}")[:300]

    async def load_accounts(self, account_ids: list[int]) -> None:
        async with self._lock:
            names = {a["id"]: a for a in self.store.list_accounts()}
            for n, account_id in enumerate(account_ids):
                self._due.pop(account_id, None)
                acc = names.get(account_id)
                if acc is None or acc["registered"] is False:
                    continue
                if n:
                    await asyncio.sleep(2)  # Omni rate limits, as in refresh()
                try:
                    secrets = self.store.account_secrets(account_id)
                    self.bus.add_secret(secrets.proxy)
                    asked = time.time()
                    raw = await asyncio.wait_for(
                        self.gateway.history(secrets, ttl=0), timeout=HISTORY_TIMEOUT
                    )
                    raw.setdefault("synced_at", asked)
                    self.history[acc["name"]] = since_added(raw, acc.get("created_at"))
                    self.prefarm[acc["name"]] = before_added(raw, acc.get("created_at"))
                    self.errors.pop(acc["name"], None)
                except Exception as e:
                    self.errors[acc["name"]] = self.bus.clean(f"{type(e).__name__}: {e}")[:300]
            self._rebuild_view()
            self.bus.notify("stats")

    def group_totals(self, start: float) -> dict[str, dict[str, Any]]:
        """window_totals() per group since `start`, but never before the group was made (after a
        regroup an earlier pair sits in two groups: one would show the win, the other the loss)."""
        made = {g["name"]: float(g["created_at"] or 0) for g in self.store.list_groups()}
        return {
            name: window_totals(self.view, members, max(start, made.get(name, start)))
            for name, members in self.groups().items()
        }

    def _rows(self, period: str) -> list[dict[str, Any]]:
        since = self.store.test_since_by_account()
        version = (self.updated_at, tuple(sorted(since.items())))
        cached = self._rows_cache.get(period)
        if cached and cached[1] == version and time.time() - cached[0] < ROWS_CACHE_SEC:
            return cached[2]
        rows = self._build_rows(period, since)
        self._rows_cache[period] = (time.time(), version, rows)
        return rows

    def _build_rows(
        self, period: str, since: dict[str, float] | None = None
    ) -> list[dict[str, Any]]:
        rows = aggregate(self.view, period, since)
        return sorted(rows, key=lambda r: (r["period"], r["account"], r["segment"]))

    def _weekly_points(self) -> list[dict[str, Any]]:
        weeks = self._rows("week")
        awarded = {
            (r["period"], r["account"])
            for r in weeks
            if r["points"] is not None and Decimal(r["points"]) > 0
        }
        return [
            {
                "period": r["period"],
                "account": r["account"],
                "segment": r["segment"],
                "points": r["points"] or "0",
                # everything spent that week (closed positions + move fees), as the cost tiles
                "cost": str(Decimal(r["burn"]) + Decimal(r["move_fees"])),
            }
            for r in weeks
            if (r["period"], r["account"]) in awarded
        ]

    def tests_report(self) -> dict[str, Any]:
        """Strategy tests side by side: each test group since its test started, next to the main
        groups over the same window (per account and per day, so group sizes do not matter)."""
        accounts = self.store.list_accounts()
        balance = {a["name"]: Decimal(str(a.get("balance") or 0)) for a in accounts}
        groups = self.store.list_groups()
        main = [m["name"] for g in groups if g["section"] != "test" for m in g["accounts"]]
        week_pts: dict[str, Decimal] = defaultdict(Decimal)
        for r in self._rows("week"):
            if r["segment"] == "test" and r["points"]:
                week_pts[r["account"]] += Decimal(r["points"])
        now = time.time()
        tests = []
        for g in groups:
            if g["section"] != "test" or not g.get("test_since"):
                continue
            start = float(g["test_since"])
            names = [m["name"] for m in g["accounts"]]

            def side(members: list[str], since: float = start) -> dict[str, Any]:
                return {
                    **window_totals(self.view, members, since),
                    "accounts": len(members),
                    "balance": str(sum((balance.get(n, Decimal(0)) for n in members), Decimal(0))),
                }

            tests.append(
                {
                    "group": g["name"],
                    "status": g.get("status"),
                    "since": start,
                    "hours": (now - start) / 3600,
                    "test": {
                        **side(names),
                        "points": str(sum((week_pts[n] for n in names), Decimal(0))),
                    },
                    "main": side(main),
                    "days": self._test_days(names, main, start, now),
                    "session": self._test_session(g, names, main, start, now, side),
                }
            )
        return {"updated_at": self.updated_at, "tests": tests}

    @staticmethod
    def _test_session(
        g: dict[str, Any],
        test: list[str],
        main: list[str],
        start: float,
        now: float,
        side: Callable[[list[str], float], dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Since the group's last START (the current run, inside the test window)."""
        if g.get("status") != "running" or not g.get("started_at"):
            return None
        since = max(start, float(g["started_at"]))
        return {
            "since": since,
            "hours": (now - since) / 3600,
            "test": side(test, since),
            "main": side(main, since),
        }

    def _test_days(
        self, test: list[str], main: list[str], start: float, now: float
    ) -> list[dict[str, Any]]:
        """The test window split by trading day (same days as the day view), newest first."""
        out = []
        day = day_start(start)
        while day < now:
            nxt = day_start(day + 26 * 3600)  # the next 23:30 (a DST day is 23 or 25 h)
            a, b = max(start, day), min(now, nxt)
            out.append(
                {
                    "day": _day_label(datetime.fromtimestamp(a, UTC)),
                    "hours": (b - a) / 3600,
                    "test": window_totals(self.view, test, a, b),
                    "main": window_totals(self.view, main, a, b),
                }
            )
            day = nxt
        return out[::-1]

    def prefarm_report(self) -> dict[str, Any]:
        known = {a["name"] for a in self.store.list_accounts()}
        rows = [
            {"account": n, **v}
            for n, v in sorted(self.prefarm.items())
            if v is not None and n in known
        ]
        return {"updated_at": self.updated_at, "rows": rows}

    def week_rows(self) -> list[dict[str, Any]]:
        return self._rows("week")

    def report(self, period: str) -> dict[str, Any]:
        groups = {a["name"]: a["group_name"] for a in self.store.list_accounts()}
        return {
            "period": period,
            "updated_at": self.updated_at,
            "refreshing": self.refreshing,
            "errors": [{"account": k, "error": v} for k, v in sorted(self.errors.items())],
            "accounts": [{"name": n, "group": g} for n, g in sorted(groups.items())],
            "rows": self._rows(period),
            # Omni awards points per weekly window; always sent so the day view can show them too.
            # Price per point uses only weeks Omni has already awarded points for, so the price
            # changes only when points change (not while the current week's cost accumulates).
            # both segments of an awarded week: the one without the points still carries its cost
            "weekly_points": self._weekly_points(),
            # expected points per (week, account): what the week's spread should earn (also in the
            # day view, for the current week)
            "points_forecast": points_forecast(self._rows("week")),
            "current_week": _week_label(datetime.now(UTC)),
            "skew": self.skew_rows(period),
        }

    def skew_rows(self, period: str) -> list[dict[str, Any]]:
        """Trend skew P/L per period and group (the workers' «Trend skew result» lines). It is
        already inside the cost (balance-based); shown apart so the lean's effect is visible."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.store.db.all(
            "SELECT ts, worker, message FROM events WHERE message LIKE 'Trend skew result%'"
        ):
            m = _SKEW_PNL.search(r["message"])
            if not m or not r["worker"]:
                continue
            at = float(r["ts"])
            label = (
                day_label(at) if period == "day" else _week_label(datetime.fromtimestamp(at, UTC))
            )
            row = out.setdefault(
                (label, r["worker"]),
                {"period": label, "group": r["worker"], "trades": 0, "wins": 0, "pnl": Decimal(0)},
            )
            v = Decimal(m.group(1))
            row["trades"] += 1
            row["wins"] += v > 0
            row["pnl"] += v
        return [{**v, "pnl": str(v["pnl"])} for _, v in sorted(out.items())]
