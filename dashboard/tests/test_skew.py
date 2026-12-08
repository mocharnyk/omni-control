# Trend skew page: open leans and closed leans from the workers' «Trend …» log lines.
from decimal import Decimal

import pytest

from dashboard.skew import skew_report

T0 = 1_795_680_000.0


def ev(dt, worker, message):
    return {"ts": T0 + dt, "worker": worker, "message": message}


EVENTS = [
    ev(0, "g01", "Trend XAUS: +0.136% (30m vs 180m) → long $48.02 (0.01341 XAUS)"),
    ev(60, "g02", "Trend US100S: +0.010% (30m vs 180m) → flat, no skew"),
    ev(
        5400,
        "g01",
        "Trend skew result XAUS: long 0.01341 · trend +0.136% · move -0.478% · P/L -0.2296 · "
        "best +0.052% @6m · worst -0.521% @23m",
    ),
    ev(5500, "g01", "Trend XAUS: -0.237% (30m vs 180m) → short $41.41 (0.01160 XAUS)"),
    ev(5600, "g03", "Trend US500S: -0.100% (30m vs 180m) → short $10.00 (0.00140 US500S)"),
    ev(
        5700,
        "g04",
        "Trend skew result US500S: long 0.00030 · trend +0.074% · move +0.149% · P/L +0.0032",
    ),
]


def test_closed_leans_pair_with_their_entry_newest_first():
    r = skew_report(EVENTS, {}, {}, now=T0 + 6000)
    assert [t["group"] for t in r["trades"]] == ["g04", "g01"]
    g01 = r["trades"][1]
    assert g01["lean"] == "long" and g01["usd"] == 48.02 and g01["opened_at"] == T0
    assert (
        g01["pnl"] == pytest.approx(-0.2296) and g01["worst"] == -0.521 and g01["worst_min"] == 23
    )
    g04 = r["trades"][0]
    assert g04["usd"] is None and g04["best"] is None  # entry not seen, old line format


def test_open_lean_needs_the_positions_and_marks_the_move():
    prices = {"XAUS": [(T0 + 5490, Decimal("3500")), (T0 + 5900, Decimal("3465"))]}
    holdings = {("g01", "XAUS"): {"long": 1400.0, "short": 1440.0}}
    r = skew_report(EVENTS, prices, holdings, now=T0 + 6000)
    assert [o["group"] for o in r["open"]] == ["g01"]  # g03 holds no positions: not open
    o = r["open"][0]
    assert o["lean"] == "short" and o["entry_price"] == 3500.0 and o["price"] == 3465.0
    assert o["move"] == pytest.approx(-1.0)
    assert o["pnl"] == pytest.approx(0.0116 * 35)  # short gains on the drop


def test_stale_lean_and_since_filter():
    holdings = {("g01", "XAUS"): {"long": 1.0, "short": 1.0}}
    r = skew_report(EVENTS, {}, holdings, now=T0 + 5500 + 5 * 3600, since=T0 + 5550)
    assert r["open"] == []  # older than any trade: the worker stopped without a result line
    assert [t["group"] for t in r["trades"]] == ["g04"]
