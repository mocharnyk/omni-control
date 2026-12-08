from decimal import Decimal

from fastapi.testclient import TestClient

from dashboard.summary import build, local_direct, money, totals


def test_local_direct_only():
    assert local_direct("127.0.0.1", {})
    assert local_direct("::1", {"host": "127.0.0.1:8790"})
    assert not local_direct("127.0.0.1", {"x-forwarded-for": "1.2.3.4"})  # via Caddy
    assert not local_direct("10.0.0.5", {})
    assert not local_direct(None, {})


def test_money():
    assert money(4_700_000) == "$4.70M"
    assert money(-48.4) == "-$48"
    assert money(Decimal("12.194"), 2) == "$12.19"
    assert money(23_456) == "$23.5K"
    assert money(None) == "—"


def row(period, account, volume, burn, points=None, fees="0"):
    return {
        "period": period,
        "account": account,
        "volume": volume,
        "burn": burn,
        "move_fees": fees,
        "points": points,
    }


def test_totals_price_uses_awarded_weeks_only():
    rows = [
        row("W50", "m1", "100000", "10", "1.0"),
        row("W50", "m2", "50000", "5", None, fees="1"),  # awarded week, other segment: counted
        row("W51", "m1", "200000", "30", None),  # not awarded yet: volume only
    ]
    t = totals(rows)
    assert t["volume"] == 350000 and t["points"] == 1 and t["awarded_cost"] == 10


def test_build_status_and_metrics():
    acc = [{"balance": "300", "realized_pnl": "-48", "positions": [1], "last_error": None}]
    groups = [{"name": "g01", "status": "running"}, {"name": "g02", "status": "stopped"}]
    out = build([row("W50", "m1", "100000", "12", "1.0")], acc, groups, ("running",), 1.0, True)
    assert out["status"] == "running"
    assert [m["label"] for m in out["metrics"][:4]] == [
        "Volume",
        "Points",
        "Price/point",
        "Realized PnL",
    ]
    assert [m["value"] for m in out["metrics"][:4]] == ["$100.0K", "1.0", "$12.00", "-$48"]
    assert out["alerts"] == []
    stopped = build([], acc, [{"name": "g01", "status": "stopped"}], ("running",), None, True)
    assert stopped["status"] == "idle" and stopped["metrics"][0]["value"] == "—"


def test_endpoints_local_only(settings, gateway):
    from dashboard.app import create_app

    app = create_app(settings, gateway=gateway)
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        assert c.get("/healthz").status_code == 200
        r = c.get("/api/summary")
        assert r.status_code == 200 and r.json()["status"] == "stopped"
        assert c.get("/api/summary", headers={"x-forwarded-for": "1.2.3.4"}).status_code == 404
    with TestClient(app) as c:  # host "testclient", not loopback
        assert c.get("/api/summary").status_code == 404
