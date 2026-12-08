# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Code so clean it squeaks
import asyncio
import random
import statistics
import time
from collections import Counter, defaultdict, deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from lib import drain, utils
from lib import telegram as tg
from lib.decorators import retry
from lib.logger import logger
from lib.utils import round_to_tick_size

from . import trend
from .execution import HedgeHoldError, close_all
from .models import MarketHoursMode, TradeConfig, TradingClient, trading_client_trace
from .smart_symbols import (
    SymbolClaims,
    choose_symbols,
    format_choice,
    load_realized_costs,
    measure_spreads,
    symbol_costs,
)
from .symbols import filter_exchange_symbols
from .trade import (
    DeltaTrade,
    DeltaTradeSummary,
    PrimePlan,
    choose_prime_plan,
    plan_delta_trades,
    plan_shares,
)

# fit_market_close: every trade ends 5-15 min before its market closes, the daily break too
# (random offsets so groups do not all trade the same minute). Holding over the daily break and
# closing ~1 h after the reopen cost $0.61-0.72 per $10k vs $0.15 for normal closes (2026-10-29,
# 10 trades), so trades are no longer held through it.
# No new trades right after a reopen while the fills are still expensive. Fills vs mark per $10k,
# 8-24.10 (no quiet window then), first 15 / 30 min after the reopen vs the rest of the day:
# gold 0.76 / 0.73 vs 0.38, silver 0.63 then normal, US100S 0.32 vs 0.34, US500S 0.42 vs 0.41.
# US100S / US500S are not dearer, so they trade from the reopen (was 55 min for every symbol).
# US30S / US2KS (no October data) are: 05.11 00:00-00:15 US30S $0.46 vs $0.05-0.10, US2KS $0.29
# vs $0.13-0.15 -> 15 min. On top, each worker waits its own random 0-20 min (REOPEN_SPREAD) so
# the groups do not all enter in the same minutes (05.11: all 14 opened 00:00:31-00:06:11).
REOPEN_QUIET_BY_SYMBOL = {
    "XAUS": timedelta(minutes=30),
    "XAGS": timedelta(minutes=30),
    "US30S": timedelta(minutes=15),
    "US2KS": timedelta(minutes=15),
}
REOPEN_QUIET = timedelta(0)  # every other symbol
REOPEN_SPREAD_SEC = 20 * 60
BEFORE_CLOSE_SEC = (5 * 60, 15 * 60)
SPREAD_HISTORY = 20  # quotes per symbol kept for the "usual spread" (median)
# exit extension: the market must still be open this long from now to keep waiting
EXTEND_MARKET_MARGIN = timedelta(minutes=10)
# Right after a close Omni may still return the old balance of some accounts (2026-10-30: the
# winning side showed +0.00, the Δ line and Telegram only the losses): wait and re-read.
BALANCE_SETTLE_SEC = 3
BALANCE_SETTLE_TRIES = 4

USD_TICK = Decimal("0.01")
SAFE_PCT = Decimal("0.96")  # leave 4% margin to avoid liquidation on leverage rounding
PNL_MISMATCH_WARN_USD = 5.0
MAX_HOLD_SLEEP = 3 * 24 * 3600  # never trust a published reopen further away than this


def _format_error(exc: BaseException) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    client_path = trading_client_trace(exc)
    return f"{msg} @ {client_path}" if client_path else msg


def calc_total_from_pct(
    balances: list[tuple[str, float]],
    leverage: int,
    pct: float,
    shares: list[Decimal] | None = None,
) -> Decimal:
    """Compute max safe total trade size from account balances in execution order.

    ordered_balances[0] is prime (gets 50% of total).
    ordered_balances[1:] are hedge accounts (split the remaining 50% equally).
    The binding constraint is the account whose balance is smallest relative to its share.
    """
    n = len(balances)
    n_hedge = n - 1
    if shares is not None:
        pass  # planned split (e.g. two primes, see trade.plan_shares)
    elif n_hedge > 0:
        shares = [Decimal("0.5")] + [Decimal("0.5") / n_hedge] * n_hedge
    else:
        shares = [Decimal("1")]

    max_totals = [
        Decimal(str(bal)) * leverage * SAFE_PCT * Decimal(str(pct)) / share
        for (_, bal), share in zip(balances, shares)
    ]
    return round_to_tick_size(min(max_totals), USD_TICK)


class Balances:
    def __init__(self, data: dict[str, float]):
        self._data = data

    @property
    def total(self) -> float:
        return sum(self._data.values())

    def items(self) -> list[tuple[str, float]]:
        return list(self._data.items())

    def log(self) -> None:
        parts = " | ".join(f"{name} {bal:.2f}" for name, bal in self._data.items())
        logger.info(f"Balances: {self.total:.2f} = {parts}")

    def log_pnl(
        self,
        prev: "Balances",
        initial_total: float | Decimal,
        last_total_pnl: float,
        moved: dict[str, float] | None = None,
    ) -> tuple[float, float]:
        """moved: deposits / withdrawals booked during the trade, left out of its Δ (the caller
        moves initial_total by every deposit / withdrawal, so Total P/L leaves them out too)."""
        moved = moved or {}
        net = {x: v - moved.get(x, 0.0) for x, v in self._data.items()}
        diff_sum = sum(net.values()) - prev.total
        diffs = " | ".join(f"{x} {net[x] - prev._data[x]:+.2f}" for x in self._data)
        total_pnl = self.total - float(initial_total)
        logger.info(f"Δ {diff_sum:+.2f} ~ {diffs}; Total P/L: {total_pnl:+.2f}")

        expected_total_pnl = last_total_pnl + diff_sum
        mismatch = total_pnl - expected_total_pnl
        if abs(mismatch) > PNL_MISMATCH_WARN_USD:
            logger.warning(
                "Unexpected P/L change: "
                f"expected {expected_total_pnl:+.2f}, actual {total_pnl:+.2f}, "
                f"Δ {mismatch:+.2f}. Possible balance movement."
            )

        return diff_sum, total_pnl


def prime_by_balance(
    accounts: list[TradingClient], bals: Balances, rng: random.Random | None = None
) -> tuple[list[TradingClient], Balances]:
    """Move a prime chosen at random weighted by balance^2 to the front: the prime takes half
    of the trade, so a richer prime allows a bigger trade, while poorer accounts still get turns."""
    items = bals.items()
    weights = [max(bal, 0.0) ** 2 for _, bal in items]
    if len(items) < 2 or sum(weights) <= 0:
        return accounts, bals
    idx = (rng or random).choices(range(len(items)), weights=weights)[0]
    order = [idx] + [i for i in range(len(items)) if i != idx]
    by_name = {acc.name: acc for acc in accounts}
    names = [items[i][0] for i in order]
    return [by_name[n] for n in names], Balances({n: dict(items)[n] for n in names})


class RepeatErrorGuard:
    def __init__(self, message_prefix: str):
        self.prefix = message_prefix
        self.last_error_key: str | None = None
        self.last_error_count = 0

    @contextmanager
    def __call__(self) -> Iterator[None]:
        try:
            yield
            self.last_error_key = None
            self.last_error_count = 0
        except Exception as e:
            error_key = _format_error(e)
            if error_key == self.last_error_key:
                self.last_error_count += 1
            else:
                self.last_error_key = error_key
                self.last_error_count = 1

            if self.last_error_count == 2:
                logger.warning(f"{self.prefix} {error_key[:200]}, continuing wait...")


class DeltaStrategy:
    """
    Delta-neutral strategy that works with any TradingClient.
    Opens opposite positions on multiple accounts.
    """

    def __init__(
        self,
        cfg: TradeConfig,
        accounts: Sequence[TradingClient],
        stop_event: asyncio.Event | None = None,
    ):
        self.cfg = cfg
        self.accounts = list(accounts)
        self.stop_event = stop_event
        self.initial_bal: float = 0.0
        self.last_total_pnl: float = 0.0
        # deposits / withdrawals are not P/L: booked since this time, read before each report
        self._moves_mark = datetime.now(UTC)
        self._bals_at = self._moves_mark  # when the trade's starting balances were read
        self.claims = SymbolClaims.from_env() if cfg.smart_symbols else None
        # recent quoted spreads per symbol (smart choice, entry gate) -> usual spread
        self.spread_hist: defaultdict[str, deque[Decimal]] = defaultdict(
            lambda: deque(maxlen=SPREAD_HISTORY)
        )
        self._fitted: dict[str, int] = {}  # symbol -> trade duration fitted to market hours
        # session start -> this worker's own extra wait after that reopen (REOPEN_SPREAD_SEC)
        self._reopen_offset: dict[datetime, timedelta] = {}
        # balances before the open trade: lets a STOP report that trade's P/L too
        self._open_trade: tuple[list[TradingClient], Balances] | None = None

    # MARK: Core trading flow

    async def _wait(self, wait_sec: float, drainable: bool = False):
        """Sleep; with drainable=True an update request (lib.drain) ends the wait early."""
        logger.info(utils.wait_msg(wait_sec))
        if not drainable:
            await utils.interruptible_sleep(wait_sec, self.stop_event)
            return
        if drain.requested():
            return
        sleeper = asyncio.ensure_future(utils.interruptible_sleep(wait_sec, self.stop_event))
        drained = asyncio.ensure_future(drain.wait())
        try:
            done, _ = await asyncio.wait({sleeper, drained}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            drained.cancel()
        if sleeper in done:
            sleeper.result()  # re-raises CancelledError when stop_event fired

    async def run(self):
        bals = await self.get_balances(self.accounts)
        self.initial_bal = bals.total
        self._moves_mark = datetime.now(UTC)  # moves before this are in initial_bal already
        # clean up leftovers from a previous run; held while any account is unreachable
        held = not await close_all(self.accounts)

        failures = 0
        while True:
            try:
                # never open new trades on top of positions kept open by a hedge hold
                if held and (held := not await close_all(self.accounts)):
                    raise HedgeHoldError(
                        "positions from the last trade are still open (account unreachable "
                        "or market closed), not trading"
                    )
                if drain.requested():
                    logger.info("Update: no open trades, exiting to restart with the update")
                    return
                print("-" * 60) if not self.cfg.group_size else None
                await self.trade_cycle()
                failures = 0
                await self._wait(self.cfg.trade_cooldown.sample(), drainable=True)
            except asyncio.CancelledError:  # stop_event triggered, time to exit
                logger.info(
                    "Stop requested, closing all positions; press Ctrl-C again only to force exit"
                )
                closed = await close_all(self.accounts)
                if closed and self._open_trade:
                    await self._report_stopped_trade()
                logger.info("Shutdown cleanup complete")
                return
            except Exception as e:
                if not held:
                    held = not await close_all(self.accounts)

                failures += 1
                if self.cfg.max_failures > 0 and failures >= self.cfg.max_failures:
                    logger.opt(exception=True).error("Too many consecutive failures, stopping")
                    await tg.on_crash(_format_error(e))
                    # TODO: return exits only this group (others keep running); raise propagates to
                    # CLI and prints ugly traceback; SystemExit(1) kills the whole process cleanly.
                    # Decide which behaviour is correct for multi-group mode.
                    return

                # positions held because their market is closed: wake up right at the reopen
                # instead of the backoff (up to 60m late) — a gap at the open hits unwatched legs
                if held and (reopen := await self._market_reopen()):
                    wait_sec = min(
                        (reopen - datetime.now(UTC)).total_seconds() + 60, MAX_HOLD_SLEEP
                    )
                    local = reopen.astimezone()
                    logger.warning(
                        f"Market closed: holding hedged positions until it reopens at "
                        f"{local:%a %d.%m %H:%M} {local.tzname()}, closing them then"
                    )
                    await self._wait(max(wait_sec, 60))
                    continue

                wait_sec = min(3 * (2 ** (failures - 1)), 60) * 60  # 3m→6m→12m→24m→48m→60m
                wait_str = utils.format_duration(wait_sec)
                error = _format_error(e)
                msg = f"Cycle failed ({failures}) {error}, retrying in {wait_str}"
                logger.warning(msg)
                await tg.on_error(error, failures, wait_sec)
                await self._wait(wait_sec, drainable=not held)

    async def trade_cycle(self):
        """Run one full trade cycle across the selected symbols."""

        self._open_trade = None  # a trade that failed earlier was cleaned up by close_all
        # 1. Get balances
        accounts = self.get_ordered_accounts()
        self._bals_at = datetime.now(UTC)
        was_bals = await self.get_balances(accounts)
        was_bals.log()
        if self.cfg.prime_by_balance and not self.cfg.first_as_prime:
            accounts, was_bals = prime_by_balance(accounts, was_bals)

        # 2. Pick symbols (markets) and build full trading plan
        duration = int(self.cfg.trade_duration.sample())
        tradeable = await self._tradeable_symbols(duration)
        if len(tradeable) < self.cfg.symbols_per_trade:
            logger.warning(
                f"Only {len(tradeable)}/{self.cfg.symbols_per_trade} symbols are tradeable "
                "for the planned window; skipping cycle"
            )
            return

        prime_plan = choose_prime_plan(len(accounts), self.cfg.max_primes)
        exp_usd = self.get_trade_size(was_bals, prime_plan)
        if self.cfg.smart_symbols and len(tradeable) > self.cfg.symbols_per_trade:
            symbols = await self._pick_smart(tradeable, exp_usd, duration)
        else:
            symbols = random.sample(tradeable, self.cfg.symbols_per_trade)
        fitted = min(self._fitted.get(s, duration) for s in symbols)
        if fitted != duration:
            how = "held over the daily break" if fitted > duration else "ends before the close"
            logger.info(
                f"Market hours: trade {utils.format_duration(duration)} → "
                f"{utils.format_duration(fitted)} ({how})"
            )
            duration = fitted
        try:
            await self._run_trades(accounts, was_bals, symbols, exp_usd, duration, prime_plan)
        finally:
            if self.claims:
                self.claims.release()

    async def _run_trades(
        self,
        accounts: list[TradingClient],
        was_bals: Balances,
        symbols: list[str],
        exp_usd: Decimal,
        duration: int,
        prime_plan: PrimePlan | None = None,
    ):
        trades = await plan_delta_trades(
            accounts,
            symbols,
            exp_usd,
            self.cfg.leverage,
            was_bals.items(),
            self.cfg.max_primes,
            prime_plan,
        )
        if trades is None:
            logger.error("No valid account combination found for trading.")
            return

        # 3. Prepare trades to execute
        prices = trend.load_prices() if self.cfg.trend_skew_on else {}
        for trade in trades:
            await trade.load_qtys()
            await trade.check_min_sizes()
            await trade.check_leverage(self.cfg.leverage)
            if self.cfg.trend_skew_on:
                self._skew(trade, prices)
            await trade.log_plan()

        # Wait until all selected markets are acceptable, then try to open them quickly.
        gate_ok = await asyncio.gather(
            *[trade.gate(self.cfg, self._entry_limit(trade.symbol)) for trade in trades]
        )
        for trade in trades:
            if trade.entry_spread is not None:
                self.spread_hist[trade.symbol].append(trade.entry_spread)
        if not all(gate_ok):
            return
        if drain.requested():
            logger.info("Update requested before opening: trade skipped")
            return

        # Notify Telegram (if enabled)
        act_usd = sum(sum(leg.size_usd for leg in trade.legs) for trade in trades)
        s_names = [trade.symbol for trade in trades]
        a_names = [leg.client.name for trade in trades for leg in trade.legs]
        a_names = list(dict.fromkeys(a_names))  # unique while preserving order
        msgid = await tg.on_trade_start(s_names, float(act_usd), a_names)
        stime = time.time()

        # 4. Open trades one by one
        self._open_trade = (accounts, was_bals)
        for trade in trades:
            await trade.open(self.cfg)

        # 5. Wait with safety checks
        success = await self.monitor_trades(trades, duration)

        # 6. Close trades one by one
        exit_prices = await self._skew_prices(trades)
        for trade in trades:
            await trade.close(self.cfg, use_limit=self.cfg.use_limit and success)
        self._log_skew_results(trades, exit_prices)

        # 7. Report P/L
        self._open_trade = None
        now_bals = await self.settled_balances(accounts, was_bals)
        moved = await self._balance_moves(accounts)
        pnl, self.last_total_pnl = now_bals.log_pnl(
            was_bals, self.initial_bal, self.last_total_pnl, moved
        )
        dur = time.time() - stime
        await tg.on_trade_stop(pnl, dur, float(act_usd), now_bals.items(), msgid)

    # MARK: Helpers

    def _skew(self, trade: DeltaTrade, prices: dict[str, list[tuple[float, Decimal]]]) -> None:
        """Trend skew at entry: lean with the trend by the symbol's skew $, or stay exactly hedged."""
        cfg = self.cfg
        if cfg.skew_value(trade.symbol) <= 0:
            return
        side_usd = sum((leg.qty for leg in trade.legs if leg.side == "bid"), Decimal(0)) * (
            trade.price or 0
        )
        usd = cfg.skew_usd(trade.symbol, side_usd)
        pct = trend.trend_pct(
            prices.get(trade.symbol, []),
            time.time(),
            cfg.trend_fast_min * 60,
            cfg.trend_slow_min * 60,
        )
        trade.trend = pct
        window = f"{cfg.trend_fast_min}m vs {cfg.trend_slow_min}m"
        side = trend.trend_side(pct, cfg.trend_min_pct)
        if side is None:
            shown = "no data" if pct is None else f"{pct:+.3f}%"
            logger.info(f"Trend {trade.symbol}: {shown} ({window}) → flat, no skew")
            return
        if cfg.trend_filter_24h:
            day = trend.day_trend(
                prices.get(trade.symbol, []), time.time(), cfg.trend_slow_min * 60
            )
            if not trend.day_agrees(side, day):
                shown = "no data" if day is None else f"{day[0]:+.3f}% / {day[1]:+.3f}%"
                logger.info(
                    f"Trend {trade.symbol}: {pct:+.3f}% ({window}) → flat, 24h against ({shown})"
                )
                return
        qty = trade.apply_skew(side, usd)
        lean = "long" if side == "bid" else "short"
        usd = qty * (trade.price or 0)
        logger.info(
            f"Trend {trade.symbol}: {pct:+.3f}% ({window}) → {lean} ${usd:.2f} ({qty} {trade.symbol})"
        )

    async def _skew_prices(self, trades: list[DeltaTrade]) -> dict[str, Decimal]:
        out = {}
        for trade in trades:
            if getattr(trade, "skew_qty", 0):
                try:
                    out[trade.symbol] = await trade.lead.client.get_price(trade.symbol)
                except Exception as e:
                    logger.warning(f"Trend skew {trade.symbol}: exit price unknown ({e})")
        return out

    def _log_skew_results(self, trades: list[DeltaTrade], exit_prices: dict[str, Decimal]) -> None:
        """P/L of the lean alone: open qty x price move (the hedge and its spread excluded)."""
        for trade in trades:
            end = exit_prices.get(trade.symbol)
            if end is None or not getattr(trade, "skew_qty", 0) or not trade.price:
                continue
            sign = 1 if trade.skew_side == "bid" else -1
            pnl = sign * trade.skew_qty * (end - trade.price)
            move = (end / trade.price - 1) * 100
            lean = "long" if trade.skew_side == "bid" else "short"
            ext = trade.skew_extremes()
            path = ""
            if ext:
                (best, best_at), (worst, worst_at) = ext
                path = (
                    f" · best {best:+.3f}% @{int(best_at // 60)}m"
                    f" · worst {worst:+.3f}% @{int(worst_at // 60)}m"
                )
            logger.info(
                f"Trend skew result {trade.symbol}: {lean} {trade.skew_qty} · trend "
                f"{trade.trend:+.3f}% · move {move:+.3f}% · P/L {pnl:+.4f}{path}"
            )

    async def monitor_trades(self, trades: list[DeltaTrade], duration: int) -> bool:
        logger.info(utils.wait_msg(duration))

        until = time.time() + duration
        exit_from = until - self.cfg.exit_search_min * 60 if self.cfg.exit_search_min else None
        extend_until = until
        if exit_from is not None and self.cfg.exit_extend_min:
            extend_until = until + self.cfg.exit_extend_min * 60
        extended_at: float | None = None
        error_guard = RepeatErrorGuard("Position safety check failed")
        combined_roi_limit = Decimal(str(self.cfg.combined_roi_limit))

        while True:
            now = time.time()
            if now >= until:
                if now >= extend_until or not await self._exit_spike(trades, extended_at is None):
                    if extended_at is not None:
                        waited = utils.format_duration(int(now - extended_at))
                        logger.info(f"Exit extension: closing after {waited} extra")
                    return True
                extended_at = extended_at or now

            if self.stop_event and self.stop_event.is_set():
                logger.info("Stop event received, exiting early")
                return False

            deadline = until if now < until else extend_until
            sleep_for = min(self.cfg.trade_heartbeat, deadline - now)
            await asyncio.sleep(max(0, sleep_for))

            with error_guard():
                summaries = await asyncio.gather(*[trade.state(self.cfg) for trade in trades])
                if any(not s.healthy for s in summaries):
                    for s in (s for s in summaries if not s.healthy):
                        logger.warning(f"Trade {s.symbol}: {s.close_reason}, closing...")
                    return False

                combined_roi = self.basket_combined_roi(summaries)
                if combined_roi is not None and abs(combined_roi) >= combined_roi_limit:
                    logger.info(f"Combined ROI hit {combined_roi:.2%}, closing...")
                    return False

                if (
                    exit_from is not None
                    and exit_from <= time.time() < until
                    and await self._exit_ready(trades, until - time.time())
                ):
                    return True

    async def _report_stopped_trade(self) -> None:
        """P/L of the trade a STOP just closed (same log line as a normal close)."""
        assert self._open_trade is not None
        accounts, was_bals = self._open_trade
        self._open_trade = None
        try:
            now_bals = await self.settled_balances(accounts, was_bals)
        except Exception as e:
            logger.warning(f"P/L of the stopped trade unknown: {e}")
            return
        moved = await self._balance_moves(accounts)
        _, self.last_total_pnl = now_bals.log_pnl(
            was_bals, self.initial_bal, self.last_total_pnl, moved
        )

    # MARK: Spreads

    def usual_spread(self, symbol: str) -> Decimal | None:
        hist = self.spread_hist.get(symbol)
        return statistics.median(hist) if hist and len(hist) >= 3 else None

    def _entry_limit(self, symbol: str) -> Decimal | None:
        """Entry gate threshold relative to the symbol's usual spread (None = config only)."""
        usual = self.usual_spread(symbol)
        if not self.cfg.entry_spread_ratio or usual is None:
            return None
        return usual * Decimal(str(self.cfg.entry_spread_ratio))

    async def _exit_ready(self, trades: list[DeltaTrade], left_sec: float) -> bool:
        """Exit search: True when closing now costs no more than the entry / usual spread."""
        parts = []
        for trade in trades:
            known = [
                x for x in (trade.entry_spread, self.usual_spread(trade.symbol)) if x is not None
            ]
            if not known:
                return False  # nothing to compare with: close on time
            limit = max(known)
            # not added to spread_hist: a run of bad quotes must not raise its own limit
            spread = await trade.exit_spread()
            if spread is None:
                return False
            if spread > limit:
                return False
            parts.append(f"{trade.symbol} {spread:.4f}% ≤ {limit:.4f}%")
        left = utils.format_duration(max(int(left_sec), 0))
        logger.info(f"Exit search: {', '.join(parts)}, closing {left} early")
        return True

    async def _exit_spike(self, trades: list[DeltaTrade], first: bool) -> bool:
        """Exit extension: True while the closing spread of any trade is a spike (> ratio x the
        usual spread) and its market stays open long enough to wait a bit more."""
        ratio = Decimal(str(self.cfg.exit_extend_ratio))
        spikes = []
        for trade in trades:
            usual = self.usual_spread(trade.symbol)
            if usual is None:
                continue
            spread = await trade.exit_spread()
            if spread is None or spread <= usual * ratio:
                continue
            if self.cfg.market_hours != MarketHoursMode.OFF:
                soon = datetime.now(UTC) + EXTEND_MARKET_MARGIN
                if not await self.accounts[0].is_symbol_tradeable(trade.symbol, soon):
                    return False  # never hold a trade into a market close
            spikes.append(f"{trade.symbol} {spread:.4f}% > {ratio}× {usual:.4f}%")
        if spikes and first:
            wait = utils.format_duration(self.cfg.exit_extend_min * 60)
            logger.info(f"Exit extension: {', '.join(spikes)}, waiting up to {wait}")
        return bool(spikes)

    async def _pick_smart(self, tradeable: list[str], exp_usd: Decimal, duration: int) -> list[str]:
        """Cheapest-spread symbols (within the ratio), spread over groups via shared claims."""
        k = self.cfg.symbols_per_trade
        spreads = await measure_spreads(self.accounts[0], tradeable, Decimal(exp_usd) / 2)
        usual = {s: self.usual_spread(s) for s in spreads}  # before adding the current quotes
        for symbol, value in spreads.items():
            if value is not None:
                self.spread_hist[symbol].append(value)
        realized = load_realized_costs()
        costs = symbol_costs(spreads, realized, usual)
        cap = self.cfg.max_groups_per_symbol if self.claims else None
        if not self.claims:
            choice = choose_symbols(costs, k, self.cfg.smart_spread_ratio)
            logger.info(format_choice(spreads, choice, Counter(), costs, realized))
            return choice.symbols
        with self.claims.locked():
            busy = self.claims.busy()
            choice = choose_symbols(costs, k, self.cfg.smart_spread_ratio, busy, cap)
            # held until the trade is closed (released in trade_cycle); expiry covers a crash
            until = (
                time.time()
                + duration
                + int(self.cfg.entry_gate_wait)
                + 30 * 60
                + self.cfg.exit_extend_min * 60
            )
            self.claims.claim(choice.symbols, until)
        logger.info(format_choice(spreads, choice, busy, costs, realized))
        return choice.symbols

    async def _tradeable_symbols(self, duration: int) -> list[str]:
        if self.cfg.market_hours == MarketHoursMode.OFF:
            return list(dict.fromkeys(self.cfg.symbols))

        now = datetime.now(UTC)
        limit_wait = self.cfg.limit_wait_budget if self.cfg.use_limit else 0
        drift = limit_wait * 2
        seq_limit = limit_wait * self.cfg.symbols_per_trade
        open_at = now + timedelta(seconds=int(self.cfg.entry_gate_wait) + seq_limit + drift)
        close_at = open_at + timedelta(seconds=int(duration) + seq_limit)

        fit = self.cfg.fit_market_close and self.cfg.market_hours == MarketHoursMode.STRICT
        self._fitted = {}

        async def check(client: TradingClient, symbol: str) -> bool:
            ok_open = await client.is_symbol_tradeable(symbol, open_at)
            if self.cfg.market_hours == MarketHoursMode.AUTO:
                return ok_open
            if not ok_open:
                return False

            symbol_close = close_at
            if fit and await self._just_reopened(client, symbol, open_at):
                return False
            if fit:
                fitted = await self._fit_duration(client, symbol, open_at, duration, seq_limit)
                if fitted is None:
                    return False
                symbol_close = open_at + timedelta(seconds=fitted + seq_limit)
                self._fitted[symbol] = min(self._fitted.get(symbol, fitted), fitted)
            return await client.is_symbol_tradeable(symbol, symbol_close)

        return await filter_exchange_symbols(self.accounts, self.cfg.symbols, check)

    async def _just_reopened(self, client: TradingClient, symbol: str, at: datetime) -> bool:
        """True during the first minutes of a session that follows a close (REOPEN_QUIET_BY_SYMBOL,
        expensive fills) plus this worker's own random spread, the same for the whole session."""
        session_start = getattr(client, "session_start", None)
        if session_start is None:
            return False
        start = await session_start(symbol, at)
        if start is None:
            return False
        offset = self._reopen_offset.setdefault(
            start, timedelta(seconds=random.randint(0, REOPEN_SPREAD_SEC))
        )
        quiet = REOPEN_QUIET_BY_SYMBOL.get(symbol, REOPEN_QUIET) + offset
        if at - start >= quiet:
            return False
        # back-to-back sessions are no reopen
        return not await client.is_symbol_tradeable(symbol, start - timedelta(seconds=1))

    async def _fit_duration(
        self, client: TradingClient, symbol: str, open_at: datetime, duration: int, seq_limit: int
    ) -> int | None:
        """Trade duration that respects the schedule: a trade that would still be open when its
        market closes (daily break or weekend) ends 5-15 minutes before the close. None when not
        even min_trade_before_close_min fits."""
        session_end = getattr(client, "session_end", None)
        next_open = getattr(client, "next_market_open", None)
        if session_end is None or next_open is None:
            return duration
        end = await session_end(symbol, open_at)
        if end is None:
            return duration
        close_at = open_at + timedelta(seconds=duration + seq_limit)
        if close_at < end:
            return duration
        reopen = await next_open(symbol, end)
        if reopen is None and await client.is_symbol_tradeable(symbol, end):
            return duration  # back-to-back sessions: no close in between
        target = end - timedelta(seconds=random.uniform(*BEFORE_CLOSE_SEC))
        fitted = int((target - open_at).total_seconds()) - seq_limit
        return fitted if fitted >= self.cfg.min_trade_before_close_min * 60 else None

    async def _market_reopen(self) -> datetime | None:
        """Earliest scheduled reopen when every symbol with an open position is closed now.
        None when it cannot be told (account unreachable, exchange without schedule, a market
        already open) — then the normal retry backoff applies."""
        try:
            positions = await asyncio.gather(*[a.positions() for a in self.accounts])
        except Exception:
            return None
        symbols = {p.symbol for ps in positions for p in ps}
        next_open = getattr(self.accounts[0], "next_market_open", None)
        if not symbols or next_open is None:
            return None
        now = datetime.now(UTC)
        try:
            opens = [await next_open(symbol, now) for symbol in sorted(symbols)]
        except Exception:
            return None
        if any(o is None for o in opens):
            return None
        return min(o for o in opens if o is not None)

    def basket_combined_roi(self, summaries: list[DeltaTradeSummary]) -> Decimal | None:
        total_pnl = sum((s.total_pnl for s in summaries), Decimal(0))
        total_entry_cost = sum((s.total_entry_cost for s in summaries), Decimal(0))
        if total_entry_cost == 0:
            return None
        return total_pnl / total_entry_cost

    @retry(max_attempts=3, delay=2.0)
    async def get_balances(self, accs: list[TradingClient]) -> Balances:
        vals = await asyncio.gather(*[acc.balance() for acc in accs])
        return Balances({acc.name: float(v) for acc, v in zip(accs, vals)})

    async def _balance_moves(self, accs: list[TradingClient]) -> dict[str, float]:
        """Deposits / withdrawals since the last report: all of them move the Total P/L baseline,
        those booked during the trade are returned to leave them out of its Δ (2026-11-02:
        top-ups during trades showed as +$24..+$137 "profit")."""
        since, self._moves_mark = self._moves_mark, datetime.now(UTC)
        during: dict[str, float] = {}
        for acc in accs:
            moves = getattr(acc, "balance_moves", None)
            if moves is None:
                continue
            try:
                items = await moves(since)
            except Exception as e:  # the report goes out anyway, unadjusted
                logger.warning(f"{acc.name}: deposits / withdrawals unknown: {e}")
                continue
            for at, amount in items:
                self.initial_bal = float(self.initial_bal) + float(amount)
                if at >= self._bals_at:
                    during[acc.name] = during.get(acc.name, 0.0) + float(amount)
        if during:
            parts = " | ".join(f"{k} {v:+.2f}" for k, v in during.items())
            logger.info(f"Deposits / withdrawals during the trade, not P/L: {parts}")
        return during

    async def settled_balances(self, accs: list[TradingClient], was: Balances) -> Balances:
        """Balances after a close: re-read while some account still shows exactly its
        pre-trade balance (Omni has not booked its close yet)."""
        before = dict(was.items())
        for _ in range(BALANCE_SETTLE_TRIES):
            await asyncio.sleep(BALANCE_SETTLE_SEC)
            bals = await self.get_balances(accs)
            if all(abs(v - before.get(k, 0.0)) >= 0.005 for k, v in bals.items()):
                break
        return bals

    def get_trade_size(self, bals: Balances, prime_plan: PrimePlan | None = None) -> Decimal:
        usd, pct = self.cfg.trade_size_usd, self.cfg.trade_size_pct
        if (usd is None) == (pct is None):
            raise RuntimeError("configure exactly one of trade_size_usd or trade_size_pct")
        if pct is not None:
            items = bals.items()
            shares = (
                plan_shares(len(items), prime_plan)
                if prime_plan is not None and prime_plan.second is not None
                else None
            )
            return calc_total_from_pct(items, self.cfg.leverage, pct, shares)
        assert usd is not None
        return Decimal(str(usd.sample()))

    def get_ordered_accounts(self) -> list[TradingClient]:
        return (
            self.accounts[:1] + utils.shuffle(self.accounts[1:])
            if self.cfg.first_as_prime
            else utils.shuffle(self.accounts)
        )
