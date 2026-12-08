import asyncio
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from lib.logger import logger
from lib.utils import find_safe_pair, random_partition, round_to_tick_size

from .execution import (
    EntryQualityEstimator,
    HedgeHoldError,
    evaluate_entry_quality,
    fill_limit_order,
    unreachable_accounts,
    wait_for_entry_quality,
)
from .models import Position, Side, TradeConfig, TradingClient, opposite_side, usd_to_qty

USD_TICK = Decimal("0.01")
SAFE_PCT = Decimal("0.96")  # leave 4% margin to avoid liquidation on leverage rounding
SIZE_DRIFT_LIMIT = Decimal("0.05")
QTY_IMBALANCE_WARN_USD = Decimal("0.10")
PRIME_SPLIT = (0.35, 0.65)  # share of the prime side taken by the first of two primes
TWO_PRIMES_CHANCE = 0.75  # with max_primes = 2: share of cycles that get two primes
# no account takes more than this share of balance x leverage. Omni asks exactly size / leverage
# as initial margin (03.11, live: m79 $2,075 -> $207.49), so 5 % (~$13 on $260) is left for the
# entry spread and price slippage; was 0.9, which made a trade size above 0.9 / 0.96 = 94 % fail
MARGIN_SAFETY = Decimal("0.95")
HEDGE_HEADROOM = Decimal("1.15")  # hedge parts get about +-10% jitter (random_partition)


@dataclass(frozen=True)
class PrimePlan:
    """How the prime side is split, decided before sizing the trade: one prime, or two where
    `second` is the second prime's position in the account order and `share` the first one's
    part of the prime side."""

    second: int | None = None
    share: float = 1.0

    @property
    def count(self) -> int:
        return 1 if self.second is None else 2


def choose_prime_plan(n_accounts: int, max_primes: int, rng=None) -> PrimePlan:
    rng = rng or random
    if max_primes < 2 or n_accounts < 4 or rng.random() >= TWO_PRIMES_CHANCE:
        return PrimePlan()
    return PrimePlan(second=rng.randrange(1, n_accounts), share=rng.uniform(*PRIME_SPLIT))


def plan_shares(n_accounts: int, plan: PrimePlan) -> list[Decimal]:
    """Planned share of the whole trade per account (account order, first = prime). With two
    primes the largest share drops from 50% to at most 32.5%, so the trade can be bigger."""
    half = Decimal("0.5")
    if plan.second is None:
        n_hedge = n_accounts - 1
        return [Decimal(1)] if n_hedge == 0 else [half] + [half / n_hedge] * n_hedge
    n_hedge = n_accounts - 2
    shares = [half / n_hedge * HEDGE_HEADROOM] * n_accounts
    shares[0] = half * Decimal(str(plan.share))
    shares[plan.second] = half * (1 - Decimal(str(plan.share)))
    return shares


def two_prime_pairs(
    balances: list[tuple[str, float]], total: Decimal, leverage: int, plan: PrimePlan
) -> list[tuple[str, Decimal]] | None:
    """Sizes for a two-prime trade sized with plan_shares; scaled down if any leg would not fit."""
    assert plan.second is not None
    names = [name for name, _ in balances]
    bals = dict(balances)
    half = Decimal(total) / 2
    hedges = [n for i, n in enumerate(names) if i not in (0, plan.second)]
    if not hedges or half <= 0:
        return None

    size1 = round_to_tick_size(half * Decimal(str(plan.share)), USD_TICK)
    parts = random_partition(float(half), len(hedges), precision=0.01)
    sizes = [round_to_tick_size(x, USD_TICK) for x in parts]
    out = [(names[0], size1), (names[plan.second], half - size1), *zip(hedges, sizes, strict=True)]

    room = [Decimal(str(bals[n])) * leverage * MARGIN_SAFETY / sz for n, sz in out if sz > 0]
    scale = min([Decimal(1), *room])
    if scale < 1:
        logger.warning(f"Two-prime plan does not fit the margin, scaling it to {scale:.0%}")
        out = [(n, round_to_tick_size(sz * scale, USD_TICK)) for n, sz in out]

    # both sides exactly equal after rounding: the last hedge takes the remainder
    prime_side = out[0][1] + out[1][1]
    out[-1] = (out[-1][0], prime_side - sum((sz for _, sz in out[2:-1]), Decimal(0)))
    if any(sz <= 0 for _, sz in out):
        return None
    return out


async def _fill_limit_order(
    client: TradingClient,
    symbol: str,
    side: Side,
    qty: Decimal,
    cfg: TradeConfig,
    reduce_only=False,
):
    return await fill_limit_order(
        client,
        symbol,
        side,
        qty,
        reduce_only=reduce_only,
        timeout=cfg.limit_wait,
        use_market_fallback=cfg.limit_market_fallback,
        max_wait_retries=cfg.limit_wait_retries,
    )


def calc_symbol_sizes(
    total: Decimal, symbols: Sequence[str], lead_side: Side
) -> dict[str, tuple[Decimal, Side]]:  # {symbol: (size, side)}
    if not symbols:
        raise ValueError("at least one symbol is required")

    if len(symbols) > 4:
        raise ValueError("up to 4 symbols are supported")

    if len(symbols) == 1:
        return {symbols[0]: (total, lead_side)}

    n_lead = len(symbols) // 2
    n_rest = len(symbols) - n_lead
    half = total * Decimal("0.5")
    out: dict[str, tuple[Decimal, Side]] = {}

    for i, symbol in enumerate(symbols):
        if i < n_lead:
            size = round_to_tick_size(half / n_lead, USD_TICK)
            side = lead_side
        else:
            size = round_to_tick_size(half / n_rest, USD_TICK)
            side = opposite_side(lead_side)
        out[symbol] = (size, side)

    return out


def split_primes(
    pairs: list[tuple[str, Decimal]],
    balances: list[tuple[str, float]],
    leverage: int,
    max_primes: int,
) -> tuple[list[tuple[str, Decimal]], int]:
    """Randomly turn one hedge into a second prime: the prime side is split unevenly between
    two accounts and the hedge side re-split between the rest. Side totals stay unchanged.
    Returns (pairs, primes); falls back to the single-prime plan when a leg would not fit."""
    if max_primes < 2 or len(pairs) < 4 or random.random() >= TWO_PRIMES_CHANCE:
        return pairs, 1

    (prime1, prime_total), rest = pairs[0], pairs[1:]
    idx = random.randrange(len(rest))
    prime2 = rest[idx][0]
    hedges = [name for i, (name, _) in enumerate(rest) if i != idx]
    hedge_total = sum((size for _, size in rest), Decimal(0))

    share = Decimal(str(random.uniform(*PRIME_SPLIT)))
    size1 = round_to_tick_size(prime_total * share, USD_TICK)
    parts = random_partition(float(hedge_total), len(hedges), precision=0.01)
    sizes = [round_to_tick_size(x, USD_TICK) for x in parts]
    sizes[-1] = hedge_total - sum(sizes[:-1], Decimal(0))
    out = [(prime1, size1), (prime2, prime_total - size1), *zip(hedges, sizes, strict=True)]

    bals = dict(balances)
    if any(sz <= 0 or Decimal(str(bals[n])) * leverage * MARGIN_SAFETY < sz for n, sz in out):
        return pairs, 1
    return out, 2


async def plan_delta_trades(
    accounts: Sequence[TradingClient],
    symbols: Sequence[str],
    total_size_usd: Decimal,
    leverage: int,
    balances: list[tuple[str, float]],
    max_primes: int = 1,
    prime_plan: PrimePlan | None = None,
) -> list["DeltaTrade"] | None:
    if prime_plan is not None and prime_plan.second is not None:
        pairs = two_prime_pairs(list(balances), total_size_usd, leverage, prime_plan)
        if pairs is None:
            return None
        n_primes = 2
    else:
        pairs = find_safe_pair(balances, float(total_size_usd), leverage, float(MARGIN_SAFETY))
        if pairs is None:
            return None
        # a planned single prime stays single (the trade was sized for it)
        primes_allowed = max_primes if prime_plan is None else 1
        pairs, n_primes = split_primes(pairs, list(balances), leverage, primes_allowed)
    if n_primes > 1:
        side = pairs[0][1] + pairs[1][1]
        primes = " + ".join(f"{name} {size / side:.0%}" for name, size in pairs[:n_primes])
        logger.info(f"Primes: {primes} vs {len(pairs) - n_primes} hedges")

    lead_side: Side = random.choice(["bid", "ask"])
    total_size = Decimal(sum(size for _, size in pairs))
    if total_size <= 0:
        logger.warning("Trade size is zero; skipping cycle")
        return None

    symbol_sizes = calc_symbol_sizes(total_size, symbols, lead_side)

    mapping = {acc.name: acc for acc in accounts}
    trades: list[DeltaTrade] = []

    for symbol, (trade_size, trade_side) in symbol_sizes.items():
        ratio = trade_size / total_size
        legs: list[DeltaLeg] = [
            DeltaLeg(
                client=mapping[name],
                side=trade_side if j < n_primes else opposite_side(trade_side),
                size_usd=Decimal(str(size)) * ratio,
            )
            for j, (name, size) in enumerate(pairs)
        ]
        trades.append(DeltaTrade(symbol=symbol, lead=legs[0], rest=legs[1:]))

    return trades


def liquidation_progress(pos: Position, price: Decimal) -> Decimal | None:
    """Share of the entry→liquidation distance the price has covered (0 = entry, 1 = liquidated).

    Negative when the price moved in the position's favour. None when the exchange gives no
    liquidation estimate.
    """
    liq = pos.liquidation_price
    if liq is None or liq <= 0 or liq == pos.entry_price:
        return None
    return (price - pos.entry_price) / (liq - pos.entry_price)


# MARK: Models


@dataclass
class DeltaLeg:
    client: TradingClient
    side: Side
    size_usd: Decimal
    qty: Decimal = Decimal(0)


@dataclass
class DeltaTradeSummary:
    symbol: str
    total_pnl: Decimal
    total_entry_cost: Decimal
    combined_roi: Decimal
    max_abs_leg_roi: Decimal
    leg_count: int
    open_leg_count: int
    has_size_drift: bool
    roi_breach: bool
    healthy: bool
    max_liq_progress: Decimal | None = None  # share of entry→liquidation distance covered
    liq_breach: bool = False

    @property
    def close_reason(self) -> str:
        if self.open_leg_count != self.leg_count:
            return f"missing positions ({self.open_leg_count}/{self.leg_count})"
        if self.has_size_drift:
            return "position size drift"
        if self.roi_breach:
            return f"leg ROI hit {self.max_abs_leg_roi:.2%}"
        if self.liq_breach:
            return f"leg reached {self.max_liq_progress:.0%} of the way to liquidation"
        return "unknown reason"


@dataclass
class DeltaTrade:
    symbol: str
    lead: DeltaLeg
    rest: list[DeltaLeg] = field(default_factory=list)
    entry_spread: Decimal | None = None  # quoted spread (%) when the gate let the trade in
    price: Decimal | None = None  # mark price the quantities were sized with (load_qtys)
    lot_size: Decimal | None = None
    # trend skew (strategy/trend.py): net qty left open towards skew_side, and the trend then
    skew_side: Side | None = None
    skew_qty: Decimal = Decimal(0)
    trend: Decimal | None = None
    # prices seen by the safety checks while the trade is open: (price, ts) of the high and the
    # low, for the skew's best / worst moment (data for a later take-profit study; no effect)
    seen_high: tuple[Decimal, float] | None = None
    seen_low: tuple[Decimal, float] | None = None
    seen_since: float | None = None

    def note_price(self, price: Decimal, ts: float | None = None) -> None:
        ts = time.time() if ts is None else ts
        self.seen_since = self.seen_since or ts
        if self.seen_high is None or price > self.seen_high[0]:
            self.seen_high = (price, ts)
        if self.seen_low is None or price < self.seen_low[0]:
            self.seen_low = (price, ts)

    def skew_extremes(self) -> tuple[tuple[Decimal, float], tuple[Decimal, float]] | None:
        """((best move %, sec after open), (worst move %, sec)) for the lean; None without data."""
        if not self.skew_qty or not self.price or not self.seen_high or not self.seen_low:
            return None
        since = self.seen_since or 0.0
        up = ((self.seen_high[0] / self.price - 1) * 100, self.seen_high[1] - since)
        down = ((self.seen_low[0] / self.price - 1) * 100, self.seen_low[1] - since)
        if self.skew_side == "bid":
            return up, down
        return (-down[0], down[1]), (-up[0], up[1])

    @property
    def legs(self) -> list[DeltaLeg]:
        return [self.lead] + self.rest

    async def load_qtys(self) -> None:
        price = await self.lead.client.get_price(self.symbol)
        lot_size = await self.lead.client.get_lot_size(self.symbol)
        self.price, self.lot_size = price, lot_size
        for leg in self.legs:
            leg.qty = usd_to_qty(leg.size_usd, price, lot_size)

        bid_qty = sum(leg.qty for leg in self.legs if leg.side == "bid")
        ask_qty = sum(leg.qty for leg in self.legs if leg.side == "ask")
        delta = bid_qty - ask_qty  # positive → bid side is larger

        if delta != 0:
            larger_side = "bid" if delta > 0 else "ask"
            last_leg = next(leg for leg in reversed(self.legs) if leg.side == larger_side)
            usd_imbalance = abs(delta) * price
            if abs(delta) >= last_leg.qty:
                logger.warning(
                    f"qty imbalance {delta} ({usd_imbalance:.2f} USD) >= "
                    f"last leg qty {last_leg.qty} — skipping adjustment"
                )
            else:
                last_leg.qty -= abs(delta)
                if usd_imbalance > QTY_IMBALANCE_WARN_USD:
                    logger.debug(f"qty imbalance adjusted: {delta} qty = {usd_imbalance:.2f} USD")

    def apply_skew(self, side: Side, usd: Decimal) -> Decimal:
        """Lean towards `side`: cut the biggest leg of the other side by ~usd (whole lots, the
        leg keeps at least one lot). Margin never grows. Returns the qty left open."""
        if not self.price or not self.lot_size or usd <= 0:
            return Decimal(0)
        against = [leg for leg in self.legs if leg.side != side]
        if not against:
            return Decimal(0)
        leg = max(against, key=lambda x: x.qty)
        qty = (usd / self.price / self.lot_size).quantize(Decimal(1)) * self.lot_size
        qty = min(qty, leg.qty - self.lot_size)
        if qty <= 0:
            return Decimal(0)
        leg.qty -= qty
        leg.size_usd = leg.qty * self.price
        self.skew_side, self.skew_qty = side, qty
        return qty

    async def log_plan(self) -> None:
        total_usd = sum(leg.size_usd for leg in self.legs)
        lead_size = self.lead.size_usd
        rest_size = " ".join(f"{leg.size_usd:.2f}" for leg in self.rest)
        rest_size = f"{sum(leg.size_usd for leg in self.rest):.2f} ({rest_size})"
        logger.info(f"Trade {self.symbol}: {total_usd:.2f} = {lead_size:.2f} + {rest_size}")

    async def check_leverage(self, leverage: int) -> None:
        async def _ensure(acc: TradingClient) -> None:
            current = await acc.get_leverage(self.symbol)
            if current is None or current != leverage:
                await acc.set_leverage(self.symbol, leverage)

        await asyncio.gather(*[_ensure(leg.client) for leg in self.legs])

    async def check_min_sizes(self):
        mins = await asyncio.gather(*[x.client.get_min_trade_usd(self.symbol) for x in self.legs])
        vals = [(act, val) for act, val in zip(self.legs, mins) if act.size_usd < val]
        if not vals:
            return

        for act, val in vals:
            name, size = act.client.name, act.size_usd
            logger.warning(f"{name}: {size:.2f} < min {val:.2f} USD for {self.symbol}")

        failed_accs = ", ".join(act.client.name for act, _ in vals)
        raise RuntimeError(f"Trade size below minimum for: {failed_accs}")

    async def gate(self, cfg: TradeConfig, max_spread: Decimal | None = None) -> bool:
        rs = await wait_for_entry_quality(
            self.lead.client,
            self.symbol,
            [(leg.side, leg.qty) for leg in self.legs],
            cfg,
            max_spread,
        )
        if rs is not None:
            self.entry_spread = rs.entry_spread_pct
        return rs is not None

    async def exit_spread(self) -> Decimal | None:
        """Quoted spread (%) for closing every leg right now."""
        legs = [(opposite_side(leg.side), leg.qty) for leg in self.legs]
        client = self.lead.client
        if isinstance(client, EntryQualityEstimator):
            quality = await client.estimate_entry_quality(self.symbol, legs)
        else:
            quality = evaluate_entry_quality(await client.get_order_book(self.symbol), legs)
        return quality.entry_spread_pct

    async def open(self, cfg: TradeConfig) -> bool:
        if cfg.use_limit:
            clt, side, qty = self.lead.client, self.lead.side, self.lead.qty
            order = await _fill_limit_order(clt, self.symbol, side, qty, cfg)
            if order is None:
                raise RuntimeError(f"Limit order failed for {clt.name} on {self.symbol}")

        legs = self.legs if not cfg.use_limit else self.rest
        vals = await asyncio.gather(
            *[leg.client.market_order(self.symbol, leg.side, leg.qty) for leg in legs]
        )

        for leg, order in zip(legs, vals):
            log = logger.bind(account=leg.client.name)
            log.debug(f"Market {leg.side} {leg.qty} {self.symbol} filled")

        # todo: report opened log with spread info
        return True

    async def close(self, cfg: TradeConfig, use_limit=False) -> None:
        # Hedge hold: never close one side while another leg cannot be reached.
        if down := await unreachable_accounts([leg.client for leg in self.legs]):
            raise HedgeHoldError(f"{', '.join(down)} unreachable, {self.symbol} left open (hedged)")

        if use_limit:
            for pos in await self._positions(self.lead.client):
                clt, side = self.lead.client, opposite_side(pos.side)
                await _fill_limit_order(clt, pos.symbol, side, pos.size, cfg, reduce_only=True)

        async def _close(leg: DeltaLeg) -> None:
            for pos in await self._positions(leg.client):
                await leg.client.close_position(pos)
                log = logger.bind(account=leg.client.name)
                log.debug(f"Closed {pos.size} {self.symbol} with market order")

        legs = self.legs if not use_limit else self.rest
        await asyncio.gather(*[_close(leg) for leg in legs])
        # todo: report closed log with spread info

    # MARK: Monitoring

    async def _positions(self, client: TradingClient) -> list[Position]:
        return [p for p in await client.positions() if p.symbol == self.symbol]

    async def state(self, cfg: TradeConfig) -> DeltaTradeSummary:
        roi_limit = Decimal(str(cfg.position_roi_limit))

        async def leg_data(
            leg: DeltaLeg,
        ) -> tuple[Decimal, Decimal, Decimal, bool, Decimal | None] | None:
            positions = await self._positions(leg.client)
            if len(positions) != 1 or positions[0].size == 0:
                return None
            pos = positions[0]
            price = await leg.client.get_price(self.symbol)
            self.note_price(price)
            entry_cost = pos.size * pos.entry_price
            sign = Decimal(1) if pos.side == "bid" else Decimal(-1)
            pnl = (pos.size * price - entry_cost) * sign
            roi = pnl / entry_cost if entry_cost else Decimal(0)
            drift = bool(leg.qty) and abs(pos.size - leg.qty) / leg.qty > SIZE_DRIFT_LIMIT
            return pnl, entry_cost, roi, drift, liquidation_progress(pos, price)

        data = [d for d in await asyncio.gather(*[leg_data(leg) for leg in self.legs]) if d]
        total_pnl = sum((d[0] for d in data), Decimal(0))
        total_entry_cost = sum((d[1] for d in data), Decimal(0))
        max_abs_roi = max((abs(d[2]) for d in data), default=Decimal(0))
        has_drift = any(d[3] for d in data)
        roi_breach = max_abs_roi >= roi_limit
        progress = [d[4] for d in data if d[4] is not None]
        max_liq = max(progress) if progress else None
        liq_limit = cfg.liquidation_close_pct
        liq_breach = bool(
            liq_limit is not None and max_liq is not None and max_liq >= Decimal(str(liq_limit))
        )

        return DeltaTradeSummary(
            symbol=self.symbol,
            total_pnl=total_pnl,
            total_entry_cost=total_entry_cost,
            combined_roi=total_pnl / total_entry_cost if total_entry_cost else Decimal(0),
            max_abs_leg_roi=max_abs_roi,
            leg_count=len(self.legs),
            open_leg_count=len(data),
            has_size_drift=has_drift,
            roi_breach=roi_breach,
            healthy=len(data) == len(self.legs)
            and not has_drift
            and not roi_breach
            and not liq_breach,
            max_liq_progress=max_liq,
            liq_breach=liq_breach,
        )
