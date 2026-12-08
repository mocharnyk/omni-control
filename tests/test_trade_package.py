# Exit search, relative entry gate, market-hours fitting and balance-weighted prime.
import random
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock

import pytest
from test_strategy import Client, make_cfg

from strategy.cycle import BEFORE_CLOSE_SEC, Balances, DeltaStrategy, prime_by_balance
from strategy.execution import EntryQuality, wait_for_entry_quality
from strategy.models import TradeConfig, TradingClient
from strategy.trade import DeltaTradeSummary

D = Decimal
HEALTHY = DeltaTradeSummary(
    symbol="XAUS",
    total_pnl=D(0),
    total_entry_cost=D(100),
    combined_roi=D(0),
    max_abs_leg_roi=D("0.01"),
    leg_count=2,
    open_leg_count=2,
    has_size_drift=False,
    roi_breach=False,
    healthy=True,
)


class ExitTrade:
    def __init__(self, entry, exits):
        self.symbol = "XAUS"
        self.entry_spread = entry
        self.exits = list(exits)
        self.asked = 0

    async def state(self, cfg):
        return HEALTHY

    async def exit_spread(self):
        self.asked += 1
        return self.exits.pop(0) if self.exits else D("0.05")


def clock(monkeypatch, step=15.0):
    """Fake time: every heartbeat sleep advances the clock by `step` seconds."""
    now = [1_000_000.0]

    async def sleep(sec):
        now[0] += max(sec, 0)

    monkeypatch.setattr("strategy.cycle.asyncio.sleep", sleep)
    monkeypatch.setattr("strategy.cycle.time.time", lambda: now[0])
    return now


async def test_exit_search_closes_early_on_a_good_spread(monkeypatch):
    now = clock(monkeypatch)
    strategy = DeltaStrategy(make_cfg(exit_search_min=5, trade_heartbeat=15), [Client("a")])
    trade = ExitTrade(D("0.0030"), [D("0.0160"), D("0.0090"), D("0.0028")])
    start = now[0]
    assert await strategy.monitor_trades([trade], 3600) is True
    elapsed = now[0] - start
    assert 3300 <= elapsed < 3600  # inside the last 5 minutes, before the planned end
    assert trade.asked == 3  # two spikes skipped, closed on the third quote
    assert not strategy.spread_hist["XAUS"]  # exit quotes never move the usual spread


async def test_exit_search_waits_until_the_end_on_bad_spreads(monkeypatch):
    now = clock(monkeypatch)
    strategy = DeltaStrategy(make_cfg(exit_search_min=5, trade_heartbeat=15), [Client("a")])
    trade = ExitTrade(D("0.0030"), [])  # always 0.05 %
    start = now[0]
    assert await strategy.monitor_trades([trade], 3600) is True
    # every heartbeat of the last 5 min (none at the end itself: it closes then anyway)
    assert now[0] - start == 3600 and trade.asked == 20


async def test_exit_search_off_or_without_reference(monkeypatch):
    clock(monkeypatch)
    strategy = DeltaStrategy(make_cfg(exit_search_min=0, trade_heartbeat=15), [Client("a")])
    trade = ExitTrade(D("0.003"), [D("0.001")])
    await strategy.monitor_trades([trade], 600)
    assert trade.asked == 0  # exit_search_min = 0: on time, no quotes
    strategy = DeltaStrategy(make_cfg(exit_search_min=5, trade_heartbeat=15), [Client("a")])
    trade = ExitTrade(None, [D("0.001")] * 30)  # no entry spread and no history
    await strategy.monitor_trades([trade], 600)
    assert trade.asked == 0


async def test_usual_spread_relaxes_exit_limit(monkeypatch):
    clock(monkeypatch)
    strategy = DeltaStrategy(make_cfg(exit_search_min=5, trade_heartbeat=15), [Client("a")])
    strategy.spread_hist["XAUS"].extend([D("0.004")] * 5)
    trade = ExitTrade(D("0.002"), [D("0.0035")])  # worse than entry, better than usual
    assert await strategy._exit_ready([trade], 120) is True


def test_entry_limit_relative_to_usual():
    strategy = DeltaStrategy(make_cfg(entry_spread_ratio=1.5), [Client("a")])
    assert strategy._entry_limit("XAUS") is None  # not enough history yet
    strategy.spread_hist["XAUS"].extend([D("0.002"), D("0.003"), D("0.0024"), D("0.016")])
    assert strategy._entry_limit("XAUS") == D("0.0027") * D("1.5")  # median of 4 = 0.0027
    off = DeltaStrategy(make_cfg(entry_spread_ratio=0), [Client("a")])
    off.spread_hist["XAUS"].extend([D("0.002")] * 5)
    assert off._entry_limit("XAUS") is None


async def test_gate_uses_tighter_limit(monkeypatch):
    quotes = [D("0.0160"), D("0.0030")]

    class Quoting(Client):
        async def estimate_entry_quality(self, symbol, legs):
            return EntryQuality(D(1), D(1), quotes.pop(0) if quotes else D("0.003"))

    cfg = TradeConfig.model_validate(
        {
            "symbols": ["XAUS"],
            "trade_duration": [60, 60],
            "trade_cooldown": [60, 60],
            "trade_size_pct": 0.5,
            "entry_gate_poll": 1,
        }
    )
    monkeypatch.setattr("strategy.execution.asyncio.sleep", AsyncMock())
    q = await wait_for_entry_quality(Quoting("a"), "XAUS", [("bid", D(1))], cfg, D("0.004"))
    assert q is not None and q.entry_spread_pct == D("0.0030")  # waited out the 0.016 spike
    q = await wait_for_entry_quality(Quoting("a"), "XAUS", [("bid", D(1))], cfg)
    assert q is not None  # without the override 0.25 % lets anything in


def test_ratio_validation():
    with pytest.raises(ValueError):
        make_cfg(entry_spread_ratio=0.5)
    assert make_cfg(entry_spread_ratio=0).entry_spread_ratio == 0


# MARK: market hours


class Sessions(Client):
    """Fri 23:00 weekend close until Mon 00:00; daily break 23:00-00:00 on weekdays."""

    def __init__(self, sessions):
        super().__init__("a")
        self.sessions = sessions

    async def session_end(self, symbol, at):
        return next((c for o, c in self.sessions if o <= at < c), None)

    async def session_start(self, symbol, at):
        return next((o for o, c in self.sessions if o <= at < c), None)

    async def next_market_open(self, symbol, at):
        if any(o <= at < c for o, c in self.sessions):
            return None
        later = [o for o, _ in self.sessions if o > at]
        return min(later) if later else None

    async def is_symbol_tradeable(self, symbol, at, reduce_only=False):
        return any(o <= at < c for o, c in self.sessions)


def utc(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


WEEK = [(utc(d - 1, 23) if d > 19 else utc(19, 0), utc(d, 23)) for d in range(19, 24)]  # Mon-Fri


def fit_strategy(**cfg):
    return DeltaStrategy(
        make_cfg(market_hours="strict", fit_market_close=True, **cfg), [Client("a")]
    )


async def test_fit_ends_before_the_daily_break():
    # holding over the break and closing after the reopen cost 4-5x a normal close (2026-10-29)
    strategy = fit_strategy()
    client = Sessions([(utc(19, 0), utc(19, 23)), (utc(20, 0), utc(20, 23))])
    open_at = utc(19, 21, 30)
    fitted = await strategy._fit_duration(client, "XAUS", open_at, 2 * 3600, 0)  # would end 23:30
    close = open_at + timedelta(seconds=fitted)
    lo, hi = BEFORE_CLOSE_SEC
    assert utc(19, 23) - timedelta(seconds=hi) <= close <= utc(19, 23) - timedelta(seconds=lo)
    # a long trade over the break ends before it as well, never after the reopen
    long = await strategy._fit_duration(client, "XAUS", utc(19, 21), 4 * 3600, 0)
    assert long is not None and utc(19, 21) + timedelta(seconds=long) < utc(19, 23)
    # less than the 30 min minimum left before the break: no trade
    assert await strategy._fit_duration(client, "XAUS", utc(19, 22, 30), 3600, 0) is None
    # ending before the break: unchanged
    assert await strategy._fit_duration(client, "XAUS", utc(19, 20), 3600, 0) == 3600


async def test_fit_shortens_before_weekend():
    strategy = fit_strategy()
    client = Sessions([(utc(23, 0), utc(23, 23)), (utc(26, 0), utc(26, 23))])  # Fri, then Mon
    open_at = utc(23, 21)
    fitted = await strategy._fit_duration(client, "XAUS", open_at, 3 * 3600, 0)
    close = open_at + timedelta(seconds=fitted)
    lo, hi = BEFORE_CLOSE_SEC
    assert utc(23, 23) - timedelta(seconds=hi) <= close <= utc(23, 23) - timedelta(seconds=lo)
    # less than the 30 min minimum left: no trade
    assert await strategy._fit_duration(client, "XAUS", utc(23, 22, 30), 3600, 0) is None
    # inside the session with room to spare: unchanged
    assert await strategy._fit_duration(client, "XAUS", utc(23, 12), 3600, 0) == 3600


async def test_fit_weekend_when_monday_is_not_listed_yet():
    # Omni lists sessions about a day ahead: on Friday there is no Monday session yet
    strategy = fit_strategy()
    client = Sessions([(utc(22, 0), utc(22, 23)), (utc(23, 0), utc(23, 23))])
    open_at = utc(23, 21)
    fitted = await strategy._fit_duration(client, "XAUS", open_at, 3 * 3600, 0)
    assert fitted is not None and open_at + timedelta(seconds=fitted) < utc(23, 23)
    # back-to-back sessions (no break at all): unchanged
    client = Sessions([(utc(23, 0), utc(23, 12)), (utc(23, 12), utc(23, 23))])
    assert await strategy._fit_duration(client, "XAUS", utc(23, 11), 3600, 0) == 3600


async def test_fit_without_schedule_is_a_no_op():
    strategy = fit_strategy()
    assert await strategy._fit_duration(Client("a"), "BTC", utc(23, 22), 3600, 0) == 3600


async def test_tradeable_symbols_use_fitted_duration(monkeypatch):
    now = utc(23, 20, 55)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("strategy.cycle.datetime", Frozen)
    client = Sessions([(utc(23, 0), utc(23, 23)), (utc(26, 0), utc(26, 23))])
    strategy = DeltaStrategy(
        make_cfg(
            symbols=["XAUS"], market_hours="strict", fit_market_close=True, entry_gate_wait=300
        ),
        [cast(TradingClient, client)],
    )
    assert await strategy._tradeable_symbols(3 * 3600) == ["XAUS"]  # instead of skipping
    assert 1.5 * 3600 < strategy._fitted["XAUS"] < 2 * 3600
    plain = DeltaStrategy(
        make_cfg(
            symbols=["XAUS"], market_hours="strict", fit_market_close=False, entry_gate_wait=300
        ),
        [cast(TradingClient, client)],
    )
    assert await plain._tradeable_symbols(3 * 3600) == []  # old behaviour without the option


# MARK: prime by balance


def test_prime_by_balance_weights():
    accs = [Client(n) for n in ("poor", "mid", "rich")]
    bals = Balances({"poor": 150.0, "mid": 200.0, "rich": 250.0})
    rng = random.Random(7)
    firsts = Counter()
    for _ in range(3000):
        ordered, ob = prime_by_balance(cast(list[TradingClient], accs), bals, rng)
        assert [a.name for a in ordered] == [n for n, _ in ob.items()]
        assert sorted(ob.items()) == sorted(bals.items())
        firsts[ordered[0].name] += 1
    # weights 150^2 : 200^2 : 250^2 = 0.18 : 0.32 : 0.50
    assert 0.15 < firsts["poor"] / 3000 < 0.21
    assert 0.46 < firsts["rich"] / 3000 < 0.54


async def test_cycle_puts_weighted_prime_first(monkeypatch):
    clients = [Client("a"), Client("b")]
    clients[0].balance_value, clients[1].balance_value = D(100), D(300)
    strategy = DeltaStrategy(make_cfg(prime_by_balance=True), cast(list[TradingClient], clients))
    seen = []

    async def plan(accounts, symbols, size, lev, bals, max_primes, prime_plan=None):
        seen.append((accounts[0].name, bals[0][0], size))
        return None

    monkeypatch.setattr("strategy.cycle.plan_delta_trades", plan)
    monkeypatch.setattr(
        "strategy.cycle.random.choices", lambda pop, weights: [weights.index(max(weights))]
    )
    await strategy.trade_cycle()
    assert seen[0][0] == "b" and seen[0][1] == "b"


def test_package_is_on_by_default():
    cfg = make_cfg()
    assert cfg.smart_symbols and cfg.fit_market_close and cfg.prime_by_balance
    assert (cfg.exit_search_min, cfg.entry_spread_ratio, cfg.max_groups_per_symbol) == (5, 1.5, 4)


# MARK: two primes sized together


def test_plan_shares():
    from strategy.trade import PrimePlan, plan_shares

    assert plan_shares(5, PrimePlan()) == [D("0.5")] + [D("0.125")] * 4  # old single-prime split
    shares = plan_shares(5, PrimePlan(second=3, share=0.65))
    assert shares[0] == D("0.325") and shares[3] == D("0.175")
    assert max(shares) == D("0.325")


def test_two_primes_allow_a_bigger_trade():
    from strategy.cycle import calc_total_from_pct
    from strategy.trade import PrimePlan, plan_shares

    bals = [("a", 190.0), ("b", 170.0), ("c", 187.0), ("d", 183.0), ("e", 188.0)]
    single = calc_total_from_pct(bals, 10, 0.85)
    double = calc_total_from_pct(bals, 10, 0.85, plan_shares(5, PrimePlan(second=2, share=0.65)))
    assert single == D("3100.80")  # 190 x 10 x 0.96 x 0.85 / 0.5
    assert D("1.45") < double / single < D("1.6")


def test_two_prime_pairs_always_fit_and_balance():
    from strategy.cycle import calc_total_from_pct
    from strategy.trade import MARGIN_SAFETY, PrimePlan, plan_shares, two_prime_pairs

    rng = random.Random(3)
    for _ in range(1000):
        n = rng.choice([4, 5])
        bals = [(f"a{i}", rng.uniform(140, 260)) for i in range(n)]
        plan = PrimePlan(second=rng.randrange(1, n), share=rng.uniform(0.35, 0.65))
        total = calc_total_from_pct(bals, 10, 0.85, plan_shares(n, plan))
        out = two_prime_pairs(bals, total, 10, plan)
        assert out is not None
        assert out[0][1] + out[1][1] == sum(sz for _, sz in out[2:])  # sides equal
        assert sum(sz for _, sz in out) == total
        caps = dict(bals)
        assert all(sz <= D(str(caps[nm])) * 10 * MARGIN_SAFETY for nm, sz in out)
        assert [nm for nm, _ in out[:2]] == ["a0", f"a{plan.second}"]


def test_trade_size_95_fits_one_and_two_primes():
    # 03.11: 95 % in the profile = 0.95 x 0.96 = 91 % of balance x leverage for the biggest leg;
    # with the old 0.9 cap a single-prime trade found no safe pair at all
    from lib.utils import find_safe_pair
    from strategy.cycle import calc_total_from_pct
    from strategy.trade import MARGIN_SAFETY, PrimePlan, plan_shares, two_prime_pairs

    rng = random.Random(5)
    for _ in range(500):
        n = rng.choice([4, 5])
        bals = [(f"a{i}", rng.uniform(140, 380)) for i in range(n)]
        total = calc_total_from_pct(bals, 10, 0.95)
        pairs = find_safe_pair(bals, float(total), 10, float(MARGIN_SAFETY))
        assert pairs is not None
        plan = PrimePlan(second=rng.randrange(1, n), share=rng.uniform(0.35, 0.65))
        total = calc_total_from_pct(bals, 10, 0.95, plan_shares(n, plan))
        out = two_prime_pairs(bals, total, 10, plan)
        assert out is not None
        caps = dict(bals)
        assert all(sz <= D(str(caps[nm])) * 10 * MARGIN_SAFETY for nm, sz in out)


def test_choose_prime_plan():
    from strategy.trade import choose_prime_plan

    rng = random.Random(1)
    plans = [choose_prime_plan(5, 2, rng) for _ in range(4000)]
    two = [p for p in plans if p.count == 2]
    assert 0.72 < len(two) / 4000 < 0.78
    assert all(1 <= p.second < 5 and 0.35 <= p.share <= 0.65 for p in two)
    assert all(choose_prime_plan(3, 2, rng).count == 1 for _ in range(50))  # needs 4+ accounts
    assert all(choose_prime_plan(5, 1, rng).count == 1 for _ in range(50))


async def test_cycle_sizes_for_two_primes(monkeypatch):
    from strategy.trade import PrimePlan

    clients = [Client(n) for n in ("a", "b", "c", "d", "e")]
    for c in clients:
        c.balance_value = D(190)
    strategy = DeltaStrategy(
        make_cfg(max_primes=2, trade_size_usd=None, trade_size_pct=0.85, prime_by_balance=False),
        cast(list[TradingClient], clients),
    )
    seen = []

    async def plan(accounts, symbols, size, lev, bals, max_primes, prime_plan=None):
        seen.append((size, prime_plan))
        return None

    monkeypatch.setattr("strategy.cycle.plan_delta_trades", plan)
    monkeypatch.setattr(
        "strategy.cycle.choose_prime_plan", lambda n, m: PrimePlan(second=1, share=0.5)
    )
    await strategy.trade_cycle()
    size, used = seen[0]
    assert used == PrimePlan(second=1, share=0.5)
    assert size > D("3100.80") * D("1.5")  # each prime holds 25% instead of 50%


async def test_no_new_trades_right_after_a_reopen():
    strategy = fit_strategy()
    client = Sessions([(utc(19, 0), utc(19, 23)), (utc(20, 0), utc(20, 23))])
    strategy._reopen_offset[utc(20, 0)] = timedelta(0)  # this worker's spread: none
    assert await strategy._just_reopened(client, "XAUS", utc(20, 0, 20)) is True
    assert await strategy._just_reopened(client, "XAUS", utc(20, 0, 31)) is False
    # US30S / US2KS are dearer for ~15 min, US100S / US500S are not
    assert await strategy._just_reopened(client, "US30S", utc(20, 0, 10)) is True
    assert await strategy._just_reopened(client, "US30S", utc(20, 0, 16)) is False
    assert await strategy._just_reopened(client, "US100S", utc(20, 0, 1)) is False
    # a worker with a 12 min spread enters 12 min later than the window
    strategy._reopen_offset[utc(20, 0)] = timedelta(minutes=12)
    assert await strategy._just_reopened(client, "US30S", utc(20, 0, 20)) is True
    assert await strategy._just_reopened(client, "US30S", utc(20, 0, 28)) is False
    assert await strategy._just_reopened(client, "US100S", utc(20, 0, 5)) is True
    assert await strategy._just_reopened(client, "XAUS", utc(19, 14)) is False
    # back-to-back sessions: no reopen, no quiet window
    client = Sessions([(utc(20, 0), utc(20, 12)), (utc(20, 12), utc(20, 23))])
    assert await strategy._just_reopened(client, "XAUS", utc(20, 12, 10)) is False
    assert await strategy._just_reopened(Client("a"), "BTC", utc(20, 0, 5)) is False


async def test_tradeable_symbols_skip_the_reopen_window(monkeypatch):
    now = utc(20, 0, 5)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("strategy.cycle.datetime", Frozen)
    client = Sessions([(utc(19, 0), utc(19, 23)), (utc(20, 0), utc(20, 23))])
    strategy = DeltaStrategy(
        make_cfg(symbols=["XAUS"], market_hours="strict", entry_gate_wait=300),
        [cast(TradingClient, client)],
    )
    assert await strategy._tradeable_symbols(3600) == []  # 00:10 opening: spreads still wide
    now = utc(20, 1)
    assert await strategy._tradeable_symbols(3600) == ["XAUS"]


class OpenUntil(Client):
    """Market open until `close` (fake clock seconds); is_symbol_tradeable checks `at`."""

    def __init__(self, name, close=None):
        super().__init__(name)
        self.close = close

    async def is_symbol_tradeable(self, symbol, at=None):
        return self.close is None or (at is not None and at.timestamp() < self.close)


async def test_exit_extension_waits_out_a_spike(monkeypatch):
    now = clock(monkeypatch)
    cfg = make_cfg(exit_search_min=5, exit_extend_min=20, trade_heartbeat=15)
    strategy = DeltaStrategy(cfg, [Client("a")])
    strategy.spread_hist["XAUS"].extend([D("0.002")] * 5)
    # last 5 min: 20 quotes, then spikes at the end and 4 heartbeats later, then 0.003 (< 2x)
    trade = ExitTrade(D("0.002"), [D("0.01")] * 25 + [D("0.003")])
    start = now[0]
    assert await strategy.monitor_trades([trade], 3600) is True
    assert now[0] - start == 3600 + 5 * 15  # closed as soon as the spike was over


async def test_exit_extension_has_a_hard_limit_and_is_off_by_default(monkeypatch):
    now = clock(monkeypatch)
    cfg = make_cfg(exit_search_min=5, exit_extend_min=10, trade_heartbeat=15)
    strategy = DeltaStrategy(cfg, [Client("a")])
    strategy.spread_hist["XAUS"].extend([D("0.002")] * 5)
    start = now[0]
    assert await strategy.monitor_trades([ExitTrade(D("0.002"), [])], 3600) is True
    assert now[0] - start == 3600 + 600
    assert make_cfg().exit_extend_min == 0
    off = DeltaStrategy(make_cfg(exit_search_min=5, trade_heartbeat=15), [Client("a")])
    off.spread_hist["XAUS"].extend([D("0.002")] * 5)
    start = now[0]
    await off.monitor_trades([ExitTrade(D("0.002"), [])], 3600)
    assert now[0] - start == 3600


async def test_exit_extension_never_holds_into_a_market_close(monkeypatch):
    now = clock(monkeypatch)
    monkeypatch.setattr(
        "strategy.cycle.datetime",
        type(
            "Fake", (), {"now": staticmethod(lambda tz=None: datetime.fromtimestamp(now[0], UTC))}
        ),
    )
    cfg = make_cfg(exit_search_min=5, exit_extend_min=30, trade_heartbeat=15, market_hours="strict")
    # the market closes 15 min after the planned end: extension stops 10 min before that
    strategy = DeltaStrategy(cfg, [OpenUntil("a", close=now[0] + 3600 + 900)])
    strategy.spread_hist["XAUS"].extend([D("0.002")] * 5)
    start = now[0]
    assert await strategy.monitor_trades([ExitTrade(D("0.002"), [])], 3600) is True
    assert 3600 <= now[0] - start <= 3600 + 300


async def test_settled_balances_reread_until_every_close_is_booked(monkeypatch):
    monkeypatch.setattr("strategy.cycle.asyncio.sleep", AsyncMock())
    a, b = Client("a"), Client("b")
    strategy = DeltaStrategy(make_cfg(), cast(list[TradingClient], [a, b]))
    was = Balances({"a": 1000.0, "b": 1000.0})
    reads = iter([D(1000), D(1000), D(1006)])  # b: old balance twice, then booked
    a.balance_value = D(994)

    async def b_balance():
        return next(reads)

    b.balance = b_balance
    bals = await strategy.settled_balances(cast(list[TradingClient], [a, b]), was)
    assert dict(bals.items()) == {"a": 994.0, "b": 1006.0}


async def test_deposits_are_not_trade_pnl(monkeypatch):
    monkeypatch.setattr("strategy.cycle.asyncio.sleep", AsyncMock())
    a, b = Client("a"), Client("b")
    strategy = DeltaStrategy(make_cfg(), cast(list[TradingClient], [a, b]))
    strategy.initial_bal = 2000.0
    start = datetime.now(UTC) - timedelta(hours=2)
    strategy._moves_mark = start
    strategy._bals_at = start + timedelta(minutes=30)  # the trade's balances read then
    before, during = start + timedelta(minutes=10), start + timedelta(hours=1)

    async def moves_a(since):
        return [(before, D(50)), (during, D(24))]  # between trades, then inside the trade

    async def moves_b(since):
        return []

    a.balance_moves, b.balance_moves = moves_a, moves_b
    was = Balances({"a": 1050.0, "b": 1000.0})  # a's first top-up is already in
    now = Balances({"a": 1079.7, "b": 999.9})  # +24 top-up, +5.7 / -0.1 trading
    moved = await strategy._balance_moves(cast(list[TradingClient], [a, b]))
    assert moved == {"a": 24.0} and strategy.initial_bal == 2074.0
    diff, total = now.log_pnl(was, strategy.initial_bal, 0.0, moved)
    assert round(diff, 2) == 5.6 and round(total, 2) == 5.6
