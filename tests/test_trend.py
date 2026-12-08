import json
import time
from decimal import Decimal as D

from strategy import trend
from strategy.trade import DeltaLeg, DeltaTrade


def series(start: float, prices: list[float], step: float = 60) -> list[tuple[float, D]]:
    return [(start + i * step, D(str(p))) for i, p in enumerate(prices)]


def test_trend_pct_fast_vs_slow_average():
    now = 10_000.0
    # 3 h of samples: flat 100 for 150 min, then 101 for the last 30 min
    s = series(now - 180 * 60, [100.0] * 150 + [101.0] * 31)
    pct = trend.trend_pct(s, now, 30 * 60, 180 * 60)
    assert pct is not None and D("0.8") < pct < D("0.85")  # 101 vs ~100.17
    assert trend.trend_side(pct, 0.02) == "bid"
    assert trend.trend_side(-pct, 0.02) == "ask"
    assert trend.trend_side(D("0.01"), 0.02) is None  # below the threshold: no skew


def test_no_trend_without_enough_history():
    now = 10_000.0
    s = series(now - 60 * 60, [100.0] * 61)  # 1 h of a 3 h window
    assert trend.trend_pct(s, now, 30 * 60, 180 * 60) is None
    assert trend.trend_side(None, 0.02) is None


def test_stale_prices_file_gives_no_trend(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"updated_at": time.time(), "prices": {"XAUS": [[1, "4000"]]}}))
    assert trend.load_prices(str(path)) == {"XAUS": [(1.0, D("4000"))]}
    path.write_text(json.dumps({"updated_at": time.time() - 3600, "prices": {"XAUS": []}}))
    assert trend.load_prices(str(path)) == {}
    assert trend.load_prices(str(tmp_path / "missing.json")) == {}


def leg(side, qty):
    return DeltaLeg(client=None, side=side, size_usd=D(qty) * 100, qty=D(qty))  # type: ignore[arg-type]


def test_skew_cuts_the_biggest_leg_against_the_trend():
    t = DeltaTrade(symbol="X", lead=leg("bid", "20"), rest=[leg("ask", "8"), leg("ask", "12")])
    t.price, t.lot_size = D(100), D("0.01")
    qty = t.apply_skew("bid", D(5))  # lean long $5 = 0.05 at 100
    assert qty == D("0.05") and t.skew_side == "bid"
    bid = sum(x.qty for x in t.legs if x.side == "bid")
    ask = sum(x.qty for x in t.legs if x.side == "ask")
    assert bid - ask == D("0.05")
    assert [x.qty for x in t.rest] == [D(8), D("11.95")]  # the biggest short leg was cut
    assert t.lead.qty == D(20)  # the long side (and its margin) unchanged


def test_skew_never_empties_a_leg():
    t = DeltaTrade(symbol="X", lead=leg("bid", "0.02"), rest=[leg("ask", "0.02")])
    t.price, t.lot_size = D(100), D("0.01")
    assert t.apply_skew("bid", D(500)) == D("0.01")  # one lot left on the short leg
    assert t.rest[0].qty == D("0.01")
    t2 = DeltaTrade(symbol="X", lead=leg("bid", "1"), rest=[leg("ask", "1")])
    assert t2.apply_skew("bid", D(5)) == 0  # no price yet: nothing changes


def cfg(**kw):
    from strategy.models import TradeConfig

    base = {
        "symbols": ["XAUS", "US100S"],
        "trade_duration": ["1h", "2h"],
        "trade_cooldown": ["5m", "9m"],
    }
    return TradeConfig.model_validate(base | kw)


def test_per_symbol_skew_overrides_the_general_amount():
    c = cfg(trend_skew_usd=7, trend_skew_by_symbol={"XAUS": 60, "US100S": 0})
    assert c.skew_value("XAUS") == 60 and c.skew_value("US100S") == 0 and c.skew_value("XAGS") == 7
    assert c.trend_skew_on
    assert cfg(trend_skew_by_symbol={"XAUS": 40}).trend_skew_on  # general 0, gold only
    assert not cfg(trend_skew_by_symbol={"XAUS": 0}).trend_skew_on
    assert not cfg().trend_skew_on


def test_per_symbol_skew_is_bounded():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        cfg(trend_skew_by_symbol={"XAUS": 900})


def _cycle_skew(c, symbol, price=D(100)):
    from strategy.cycle import DeltaStrategy

    t = DeltaTrade(symbol=symbol, lead=leg("bid", "20"), rest=[leg("ask", "20")])
    t.price, t.lot_size = price, D("0.01")
    now = time.time()
    prices = {symbol: series(now - 180 * 60, [100.0] * 150 + [101.0] * 31)}  # uptrend
    DeltaStrategy._skew(type("S", (), {"cfg": c})(), t, prices)  # type: ignore[arg-type]
    return t


def test_cycle_leans_by_the_symbols_own_amount():
    c = cfg(trend_skew_usd=5, trend_skew_by_symbol={"XAUS": 60, "US100S": 0})
    assert _cycle_skew(c, "XAUS").skew_qty == D("0.6")  # $60 at 100
    assert _cycle_skew(c, "XAGS").skew_qty == D("0.05")  # general $5
    t = _cycle_skew(c, "US100S")  # 0 = exactly hedged
    assert not getattr(t, "skew_qty", 0) and t.rest[0].qty == D(20)


def test_skew_in_percent_scales_with_the_trade():
    import pytest
    from pydantic import ValidationError

    c = cfg(trend_skew_unit="pct", trend_skew_by_symbol={"XAUS": 2.5})
    assert c.skew_usd("XAUS", D(4000)) == D(100) and c.skew_usd("XAUS", D(1000)) == D(25)
    # each side is 20 x $100 = $2000 here: 2.5 % = $50 = 0.5 at 100
    assert _cycle_skew(c, "XAUS").skew_qty == D("0.5")
    assert cfg(trend_skew_usd=60).skew_usd("XAUS", D(1000)) == D(60)  # $ mode ignores the size
    with pytest.raises(ValidationError):
        cfg(trend_skew_unit="pct", trend_skew_by_symbol={"XAUS": 60})  # 60 % is surely a $ value


def test_skew_extremes_follow_the_lean():
    t = DeltaTrade(symbol="X", lead=leg("bid", "20"), rest=[leg("ask", "20")])
    t.price, t.lot_size = D(100), D("0.01")
    for i, p in enumerate([100, 101.5, 99, 100.5]):
        t.note_price(D(str(p)), ts=1000 + i * 600)
    assert t.skew_extremes() is None  # no lean, no data line
    t.skew_side, t.skew_qty = "bid", D("0.05")
    (best, best_at), (worst, worst_at) = t.skew_extremes()
    assert best == D("1.5") and best_at == 600 and worst == D(-1) and worst_at == 1200
    t.skew_side = "ask"  # short: the low is the best moment
    (best, best_at), (worst, _) = t.skew_extremes()
    assert best == D(1) and best_at == 1200 and worst == D("-1.5")


def test_day_trend_filter():
    now = 200_000.0
    # a day rising 100 -> 110, then a 3h dip: the fast/slow signal says down, the day says up
    day = series(now - 24 * 3600, [100 + i * 10 / 1440 for i in range(1441)])
    d = trend.day_trend(day, now, 180 * 60)
    assert d is not None and d[0] > 0 and d[1] > D("9.9")
    assert trend.day_agrees("bid", d) and not trend.day_agrees("ask", d)
    falling = series(now - 24 * 3600, [110 - i * 10 / 1440 for i in range(1441)])
    assert trend.day_agrees("ask", trend.day_trend(falling, now, 180 * 60))
    # the two day measures disagree (3h above the day average, price below 24h ago): no lean
    mixed = series(now - 24 * 3600, [105] + [100] * 1259 + [104] * 181)
    m = trend.day_trend(mixed, now, 180 * 60)
    assert m is not None and m[0] > 0 > m[1]
    assert not trend.day_agrees("bid", m) and not trend.day_agrees("ask", m)


def test_day_trend_needs_a_day_of_prices():
    now = 200_000.0
    assert trend.day_trend(series(now - 12 * 3600, [100.0] * 721), now, 180 * 60) is None
    assert not trend.day_agrees("bid", None)
    gappy = series(now - 24 * 3600, [100.0] * 1441, step=60)[:1] + series(
        now - 3 * 3600, [101.0] * 181
    )
    assert trend.day_trend(gappy, now, 180 * 60) is None  # under 80 % of the day covered
