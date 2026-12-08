import random
from decimal import Decimal
from typing import cast

import pytest

from strategy import Side, TradingClient
from strategy.cycle import SAFE_PCT, calc_total_from_pct
from strategy.trade import calc_symbol_sizes, plan_delta_trades, split_primes


class Client:
    def __init__(self, name: str):
        self.name = name


@pytest.mark.parametrize(
    ("symbols", "expected"),
    [
        (["BTC"], {"BTC": ("100", "bid")}),
        (["BTC", "ETH"], {"BTC": ("50", "bid"), "ETH": ("50", "ask")}),
        (
            ["BTC", "ETH", "SOL"],
            {"BTC": ("50", "bid"), "ETH": ("25", "ask"), "SOL": ("25", "ask")},
        ),
        (
            ["BTC", "ETH", "SOL", "XRP"],
            {
                "BTC": ("25", "bid"),
                "ETH": ("25", "bid"),
                "SOL": ("25", "ask"),
                "XRP": ("25", "ask"),
            },
        ),
    ],
    ids=["1", "2", "3", "4"],
)
def test_symbol_sizes(symbols, expected):
    expected = {symbol: (Decimal(size), side) for symbol, (size, side) in expected.items()}
    assert calc_symbol_sizes(Decimal(100), symbols, "bid") == expected


def test_symbol_count():
    with pytest.raises(ValueError, match="at least one"):
        calc_symbol_sizes(Decimal(100), [], "bid")
    with pytest.raises(ValueError, match="up to 4"):
        calc_symbol_sizes(Decimal(100), ["A", "B", "C", "D", "E"], "bid")


async def test_plan_is_neutral(monkeypatch):
    accounts = [Client("prime"), Client("a"), Client("b")]
    monkeypatch.setattr(
        "strategy.trade.find_safe_pair",
        lambda *_: [("prime", Decimal(40)), ("a", Decimal(10)), ("b", Decimal(30))],
    )
    monkeypatch.setattr("strategy.trade.random.choice", lambda _: "bid")

    trades = await plan_delta_trades(
        cast(list[TradingClient], accounts),
        ["BTC", "ETH"],
        Decimal(100),
        10,
        [(account.name, 1000.0) for account in accounts],
    )

    assert trades is not None
    for trade in trades:
        totals: dict[Side, Decimal] = {"bid": Decimal(0), "ask": Decimal(0)}
        for leg in trade.legs:
            totals[leg.side] += leg.size_usd
        assert totals["bid"] == totals["ask"] == Decimal(20)

    for account in accounts:
        bids = sum(
            (
                leg.size_usd
                for trade in trades
                for leg in trade.legs
                if leg.client is account and leg.side == "bid"
            ),
            Decimal(0),
        )
        asks = sum(
            (
                leg.size_usd
                for trade in trades
                for leg in trade.legs
                if leg.client is account and leg.side == "ask"
            ),
            Decimal(0),
        )
        assert bids == asks


async def test_plan_without_pair(monkeypatch):
    monkeypatch.setattr("strategy.trade.find_safe_pair", lambda *_: None)
    accounts = cast(list[TradingClient], [Client("a"), Client("b")])

    assert await plan_delta_trades(accounts, ["BTC"], Decimal(100), 10, []) is None


async def test_plan_zero_pair(monkeypatch):
    monkeypatch.setattr(
        "strategy.trade.find_safe_pair",
        lambda *_: [("a", Decimal(0)), ("b", Decimal(0))],
    )
    accounts = cast(list[TradingClient], [Client("a"), Client("b")])

    assert await plan_delta_trades(accounts, ["BTC"], Decimal(100), 10, []) is None


@pytest.mark.parametrize(
    ("balances", "expected"),
    [
        ([1000.0, 500.0], 500 * 10 * SAFE_PCT / Decimal("0.5")),
        ([100.0, 900.0], 100 * 10 * SAFE_PCT / Decimal("0.5")),
        ([900.0, 100.0, 900.0], 100 * 10 * SAFE_PCT / Decimal("0.25")),
        ([300.0, 200.0, 200.0], 300 * 10 * SAFE_PCT / Decimal("0.5")),
    ],
    ids=["hedge", "prime", "split", "prime-cap"],
)
def test_trade_size_limit(balances, expected):
    named = [(str(index), balance) for index, balance in enumerate(balances)]
    assert calc_total_from_pct(named, leverage=10, pct=1.0) == expected


def test_trade_size_pct():
    balances = [("prime", 1000.0), ("hedge", 1000.0)]
    full = calc_total_from_pct(balances, leverage=10, pct=1.0)
    partial = calc_total_from_pct(balances, leverage=10, pct=0.1)

    assert partial == full / 10


# MARK: Two primes


async def _plan(n_accounts: int, max_primes: int, size: int = 3000, bal: float = 200.0):
    accounts = [Client(f"a{i}") for i in range(n_accounts)]
    random.shuffle(accounts)  # DeltaStrategy.get_ordered_accounts shuffles every cycle
    return await plan_delta_trades(
        cast(list[TradingClient], accounts),
        ["BTC", "ETH", "SOL", "XRP"],
        Decimal(size),
        10,
        [(a.name, bal) for a in accounts],
        max_primes,
    )


async def test_two_primes_stay_neutral_and_vary():
    seen_primes: set[int] = set()
    prime_sets: set[frozenset[str]] = set()
    for _ in range(500):
        trades = await _plan(5, max_primes=2)
        assert trades is not None
        for trade in trades:
            totals: dict[Side, Decimal] = {"bid": Decimal(0), "ask": Decimal(0)}
            for leg in trade.legs:
                totals[leg.side] += leg.size_usd
                assert leg.size_usd > 0
            assert abs(totals["bid"] - totals["ask"]) <= Decimal("0.02")
        lead_side = trades[0].lead.side
        primes = [leg for leg in trades[0].legs if leg.side == lead_side]
        seen_primes.add(len(primes))
        prime_sets.add(frozenset(leg.client.name for leg in primes))
        if len(primes) == 2:
            share = primes[0].size_usd / (primes[0].size_usd + primes[1].size_usd)
            assert Decimal("0.34") <= share <= Decimal("0.66")
    assert seen_primes == {1, 2}
    assert len(prime_sets) > 10  # roles rotate between accounts


async def test_one_prime_when_disabled_or_small_group():
    for n, max_primes in [(5, 1), (3, 2), (2, 2)]:
        for _ in range(50):
            trades = await _plan(n, max_primes)
            assert trades is not None
            side = trades[0].lead.side
            assert sum(1 for leg in trades[0].legs if leg.side == side) == 1


def test_split_primes_falls_back_without_margin(monkeypatch):
    monkeypatch.setattr(
        "strategy.trade.random.random", lambda: 0.1
    )  # below TWO_PRIMES_CHANCE: try two primes
    pairs = [("p", Decimal(1000)), ("a", Decimal(400)), ("b", Decimal(300)), ("c", Decimal(300))]
    # c and b can carry only 90 USD each (10 * 10 * 0.9): re-split hedges cannot fit
    balances = [("p", 200.0), ("a", 200.0), ("b", 10.0), ("c", 10.0)]

    assert split_primes(pairs, balances, 10, 2) == (pairs, 1)


def test_disabled_plan_is_unchanged(monkeypatch):
    calls = []
    monkeypatch.setattr("strategy.trade.random.random", lambda: calls.append(1) or 0.9)
    pairs = [("p", Decimal(10)), ("a", Decimal(4)), ("b", Decimal(3)), ("c", Decimal(3))]

    assert split_primes(pairs, [], 10, 1) == (pairs, 1)
    assert calls == []  # no extra randomness consumed when the option is off


async def test_two_primes_chance():
    two = 0
    for _ in range(2000):
        trades = await _plan(5, max_primes=2)
        assert trades is not None
        side = trades[0].lead.side
        two += sum(1 for leg in trades[0].legs if leg.side == side) == 2
    assert 0.70 < two / 2000 < 0.80  # TWO_PRIMES_CHANCE = 0.75
