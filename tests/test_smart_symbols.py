import json
import os
import random
import time
from collections import Counter
from decimal import Decimal

import pytest

from strategy.execution import EntryQuality
from strategy.models import TradeConfig
from strategy.smart_symbols import SymbolClaims, choose_symbols, format_choice, symbol_spread

D = Decimal
SPREADS = {"US100S": D("0.020"), "US500S": D("0.026"), "XAUS": D("0.012"), "XAGS": D("0.050")}


def test_skips_symbols_worse_than_ratio():
    seen = set()
    for seed in range(200):
        choice = choose_symbols(SPREADS, 1, 1.5, rng=random.Random(seed))
        seen.update(choice.symbols)
    # best XAUS 0.012 -> limit 0.018: only XAUS qualifies
    assert seen == {"XAUS"}
    choice = choose_symbols(SPREADS, 1, 2.5, rng=random.Random(1))
    assert choice.allowed == ["XAUS", "US100S", "US500S"]  # 0.050 > 0.030 is out
    assert "XAGS" not in choice.allowed


def test_random_among_allowed():
    seen = Counter()
    for seed in range(400):
        seen.update(choose_symbols(SPREADS, 1, 2.5, rng=random.Random(seed)).symbols)
    assert set(seen) == {"XAUS", "US100S", "US500S"}
    assert min(seen.values()) > 80  # roughly uniform, not always the cheapest


def test_busy_limit_moves_to_next_cheapest():
    busy = Counter({"XAUS": 3})
    choice = choose_symbols(SPREADS, 1, 1.5, busy, max_per_symbol=3, rng=random.Random(0))
    assert choice.full == ["XAUS"]
    assert choice.symbols == ["US100S"]  # next cheapest free one, even beyond the ratio
    # everything full: still trade the cheapest instead of skipping the cycle
    busy = Counter(dict.fromkeys(SPREADS, 3))
    choice = choose_symbols(SPREADS, 1, 1.5, busy, max_per_symbol=3, rng=random.Random(0))
    assert choice.symbols == ["XAUS"]


def test_no_limit_when_cap_is_none():
    busy = Counter({"XAUS": 9})
    assert choose_symbols(SPREADS, 1, 1.5, busy, None).symbols == ["XAUS"]


def test_missing_quotes():
    spreads = {"US100S": None, "XAUS": D("0.02"), "XAGS": None}
    assert choose_symbols(spreads, 1, 1.5).symbols == ["XAUS"]
    choice = choose_symbols({"A": None, "B": None}, 1, 1.5, rng=random.Random(0))
    assert choice.fallback and choice.symbols[0] in {"A", "B"}


def test_two_symbols_per_trade():
    choice = choose_symbols(SPREADS, 2, 1.5, rng=random.Random(0))
    assert len(choice.symbols) == 2 and len(set(choice.symbols)) == 2
    assert choice.symbols[0] == "XAUS" or "XAUS" in choice.symbols


def test_format_choice():
    busy = Counter({"US100S": 2})
    choice = choose_symbols(SPREADS, 1, 1.5, busy, 3, rng=random.Random(0))
    line = format_choice(SPREADS, choice, busy)
    assert line.startswith("Smart symbols: XAUS 0.0120%")
    assert "XAGS 0.0500% ✗" in line and "US100S 0.0200% [2] ✗" in line and line.endswith("→ XAUS")


def test_claims_count_other_live_workers(tmp_path):
    a, b, c = (SymbolClaims(tmp_path, n) for n in ("g01", "g02", "g03"))
    a.claim(["XAUS"], time.time() + 600)
    b.claim(["XAUS"], time.time() + 600)
    c.claim(["US100S"], time.time() - 1)  # expired
    assert c.busy() == Counter({"XAUS": 2})
    assert a.busy() == Counter({"XAUS": 1})  # own claim is not counted
    a.release()
    a.release()  # idempotent
    assert c.busy() == Counter({"XAUS": 1})


@pytest.mark.skipif(os.name != "posix", reason="pid liveness is POSIX only")
def test_claims_ignore_dead_pid(tmp_path):
    (tmp_path / "g09.json").write_text(
        json.dumps({"symbols": ["XAUS"], "until": time.time() + 600, "pid": 2**22 + 7})
    )
    assert SymbolClaims(tmp_path, "g01").busy() == Counter()


def test_claims_from_env(tmp_path, monkeypatch):
    monkeypatch.delenv("DF_SYMBOL_CLAIMS_DIR", raising=False)
    assert SymbolClaims.from_env() is None
    monkeypatch.setenv("DF_SYMBOL_CLAIMS_DIR", str(tmp_path / "claims"))
    monkeypatch.setenv("DF_WORKER_NAME", "g05")
    claims = SymbolClaims.from_env()
    assert claims and claims.path == tmp_path / "claims" / "g05.json"
    with claims.locked():
        claims.claim(["US500S"], time.time() + 60)
    assert json.loads(claims.path.read_text())["symbols"] == ["US500S"]


class FakeClient:
    name = "acc"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list = []

    async def get_price(self, symbol):
        if self.fail:
            raise RuntimeError("boom")
        return D("100")

    async def get_lot_size(self, symbol):
        return D("0.01")

    async def estimate_entry_quality(self, symbol, legs):
        self.calls.append((symbol, legs))
        return EntryQuality(D("100.1"), D("99.9"), D("0.2"))


async def test_symbol_spread_quotes_planned_size():
    client = FakeClient()
    assert await symbol_spread(client, "XAUS", D("1555")) == D("0.2")
    assert client.calls == [("XAUS", [("bid", D("15.55")), ("ask", D("15.55"))])]
    assert await symbol_spread(FakeClient(fail=True), "XAUS", D("1555")) is None


def test_config_defaults_and_bounds():
    base = {
        "symbols": ["XAUS"],
        "trade_duration": ["1h", "2h"],
        "trade_cooldown": ["10m", "15m"],
        "trade_size_pct": 0.5,
    }
    cfg = TradeConfig.model_validate(base)
    assert (cfg.smart_symbols, cfg.smart_spread_ratio, cfg.max_groups_per_symbol) == (True, 1.5, 4)
    with pytest.raises(ValueError):
        TradeConfig.model_validate({**base, "smart_spread_ratio": 0.9})


# MARK: realized cost


def test_load_realized_costs(tmp_path):
    from strategy.smart_symbols import load_realized_costs

    f = tmp_path / "c.json"
    f.write_text(json.dumps({"updated": 1000.0, "symbols": {"XAUS": {"per10k": 0.17}}}))
    assert load_realized_costs(str(f), now=1000 + 3600) == {"XAUS": D("0.17")}
    assert load_realized_costs(str(f), now=1000 + 4 * 3600) == {}  # stale
    assert load_realized_costs(str(tmp_path / "missing.json")) == {}
    f.write_text("{broken")
    assert load_realized_costs(str(f)) == {}


def test_realized_cost_beats_cheap_looking_quote():
    from strategy.smart_symbols import symbol_costs

    quotes = {
        "XAUS": D("0.0024"),
        "XAGS": D("0.0028"),
        "US100S": D("0.0053"),
        "US500S": D("0.0083"),
    }
    realized = {"XAUS": D("0.17"), "XAGS": D("0.67"), "US100S": D("0.32")}
    costs = symbol_costs(quotes, realized, {})
    # US500S has no fills: its quote is scaled by the median fills/quote of the others (0.71)
    assert {k: v for k, v in costs.items() if k != "US500S"} == realized
    assert D("0.58") < costs["US500S"] < D("0.60")
    choice = choose_symbols(costs, 1, 1.5, rng=random.Random(0))
    assert choice.allowed == ["XAUS"]  # silver looked cheap by quote but is 4x by fills
    busy = Counter({"XAUS": 4})
    assert choose_symbols(costs, 1, 1.5, busy, 4).symbols == ["US100S"]  # next cheapest by fills


def test_quote_spike_raises_cost():
    from strategy.smart_symbols import symbol_costs

    quotes = {"XAUS": D("0.0148"), "XAGS": D("0.0028")}
    usual = {"XAUS": D("0.0024"), "XAGS": D("0.0028")}
    costs = symbol_costs(quotes, {"XAUS": D("0.17"), "XAGS": D("0.67")}, usual)
    assert costs["XAUS"] > costs["XAGS"]  # gold right after the reopen: 0.17 x 6.2 = 1.05
    assert symbol_costs({"A": None}, {}, {}) == {"A": None}


def test_format_choice_with_costs():
    from strategy.smart_symbols import symbol_costs

    quotes = {"XAUS": D("0.0024"), "XAGS": D("0.0028")}
    realized = {"XAUS": D("0.17")}
    costs = symbol_costs(quotes, realized, {})
    choice = choose_symbols(costs, 1, 1.5, rng=random.Random(0))
    line = format_choice(quotes, choice, Counter({"XAUS": 1}), costs, realized)
    assert line.startswith("Smart symbols: XAUS $0.17 (q 0.0024%) [1]")
    assert "XAGS ~$0.20 (q 0.0028%)" in line  # quote x gold's fills/quote (0.71)


def test_symbols_without_fills_are_scaled_like_the_traded_ones():
    from strategy.smart_symbols import symbol_costs

    # 07.11 g07: AVAX filled at ~half its quote, the others had no fills yet and were all
    # dropped as "1.5x dearer" by their raw quote, so AVAX was picked 22 times in a row
    quotes = {"AVAX": D("0.0759"), "LINK": D("0.0642"), "UNI": D("0.0684"), "SUI": D("0.0825")}
    costs = symbol_costs(quotes, {"AVAX": D("3.80")}, {})
    assert costs["LINK"] < costs["AVAX"] < costs["SUI"]
    choice = choose_symbols(costs, 1, 1.5, rng=random.Random(0))
    assert set(choice.allowed) == {"AVAX", "LINK", "UNI", "SUI"}
    # no realized data at all: plain quotes, as before
    assert symbol_costs({"A": D("0.01")}, {}, {}) == {"A": D("1.00")}
