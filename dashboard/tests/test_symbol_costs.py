import json

from dashboard.symbol_costs import realized_costs, write_symbol_costs


def fill(symbol, side, price, mark, qty, ts="2026-10-21T08:00:00Z", status="confirmed"):
    return {
        "instrument": {"underlying": symbol},
        "side": side,
        "price": str(price),
        "mark_price": str(mark),
        "qty": str(qty),
        "created_at": ts,
        "status": status,
    }


HISTORY = {
    "a": {
        "trades": [
            fill("XAUS", "buy", 4000.1, 4000.0, 5),  # paid 0.5 on 20,000.5
            fill("XAUS", "sell", 3999.9, 4000.0, 5),  # paid 0.5 on 19,999.5
            fill("XAGS", "buy", 50.004, 50.0, 1000),  # paid 4 on 50,004
            fill("XAGS", "buy", 50.0, 50.0, 1, ts="2026-10-19T08:00:00Z"),  # too old
            fill("US100S", "buy", 25000.5, 25000, 0.1),  # only 2.5k volume: not trusted
            fill("XAUS", "buy", 1, 0, 1, status="failed"),
        ]
    }
}
SINCE = 1792569600.0  # 2026-10-21 00:00 UTC


def test_realized_costs():
    out = realized_costs(HISTORY, since=SINCE)
    assert set(out) == {"XAUS", "XAGS"}
    assert out["XAUS"]["per10k"] == 0.25 and out["XAUS"]["fills"] == 2
    assert abs(out["XAGS"]["per10k"] - 0.8) < 0.001


def test_write_symbol_costs(tmp_path):
    path = tmp_path / "runtime" / "symbol-costs.json"
    write_symbol_costs(HISTORY, path, now=SINCE + 12 * 3600)
    data = json.loads(path.read_text())
    assert data["updated"] == SINCE + 12 * 3600 and data["window_hours"] == 24
    assert set(data["symbols"]) == {"XAUS", "XAGS"}


def test_week_fallback_for_rarely_traded_symbols(tmp_path):
    history = {
        "a": {
            "trades": [
                fill("XAUS", "buy", 4000.1, 4000.0, 5),
                fill("XAUS", "sell", 3999.9, 4000.0, 5),
                # US500S: only fills from 3 days ago, enough volume for the week window
                fill("US500S", "buy", 6000.3, 6000.0, 5, ts="2026-10-18T08:00:00Z"),
            ]
        }
    }
    path = tmp_path / "symbol-costs.json"
    data = write_symbol_costs(history, path, now=SINCE + 12 * 3600)
    assert data["symbols"]["US500S"]["window_hours"] == 168
    assert abs(data["symbols"]["US500S"]["per10k"] - 0.5) < 0.001
    assert "window_hours" not in data["symbols"]["XAUS"]  # the last day is enough
