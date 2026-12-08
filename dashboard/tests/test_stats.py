# Volume / cost statistics: same aggregation rules as the engine's `stats` command.
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from dashboard.stats import (
    aggregate,
    complete_until,
    cut_history,
    one_mark_upnl_error,
    points_forecast,
)

from .conftest import add_account
from .test_workers import wait_for


def trade(ts, price, qty, status="confirmed", id_="t"):
    return {"id": id_, "created_at": ts, "price": price, "qty": qty, "status": status}


def transfer(ts, qty, kind="realized_pnl", status="confirmed"):
    return {"id": ts + kind, "created_at": ts, "qty": qty, "transfer_type": kind, "status": status}


HISTORY = {
    "acc1": {
        "trades": [
            trade("2026-09-29T10:00:00Z", "100", "2"),  # 200
            trade("2026-09-29T11:00:00Z", "100", "-1"),  # sells count as volume too: 100
            trade("2026-09-30T10:00:00Z", "50", "1"),  # 50
            trade("2026-09-30T12:00:00Z", "999", "1", status="failed"),  # ignored
        ],
        "transfers": [
            transfer("2026-09-29T12:00:00Z", "-0.30"),
            transfer("2026-09-29T13:00:00Z", "-0.05", kind="funding"),
            transfer("2026-09-29T14:00:00Z", "500", kind="deposit"),  # not P/L
            transfer("2026-09-30T12:00:00Z", "0.10"),
        ],
        "points": [{"start_window": datetime(2026, 9, 24, tzinfo=UTC), "total_points": "7.5"}],
    }
}


def test_daily_aggregation():
    rows = {r["period"]: r for r in aggregate(HISTORY, "day")}
    assert rows["2026-09-29"]["volume"] == "300"
    assert rows["2026-09-29"]["trades"] == 2
    assert rows["2026-09-29"]["burn"] == "0.35"  # fees/funding lost = cost
    assert rows["2026-09-30"]["volume"] == "50"
    assert rows["2026-09-30"]["burn"] == "-0.10"  # net gain that day
    assert all(r["points"] is None for r in rows.values())  # points are weekly only


def test_weekly_aggregation_includes_points():
    rows = aggregate(HISTORY, "week")
    assert sum(float(r["volume"]) for r in rows) == 350
    assert round(sum(float(r["burn"]) for r in rows), 2) == 0.25
    assert any(r["points"] == "7.5" for r in rows)
    assert all(r["period"].startswith("W") for r in rows)


def test_stats_api_refresh(client, auth, gateway):
    add_account(client, auth, 1)
    # the account was in the dashboard before this history (stats start when it is added)
    client.app.state.svc.db.run("UPDATE accounts SET created_at = 0")
    gateway.history_data = HISTORY
    # before the history sync only balance snapshots exist: no trades yet
    assert all(r["trades"] == 0 for r in client.get("/api/stats?period=day").json()["rows"])
    assert client.post("/api/stats/refresh", headers=auth).json()["started"] is True
    report = wait_for(lambda: (r := client.get("/api/stats?period=day").json())["updated_at"] and r)
    assert {r["period"] for r in report["rows"] if r["trades"]} == {"2026-09-29", "2026-09-30"}
    assert [p["points"] for p in report["weekly_points"]] == ["7.5"]  # visible in the day view too
    assert "cost" in report["weekly_points"][0]  # cost of the awarded week only
    assert report["current_week"].startswith("W")
    assert report["errors"] == []
    # a second manual refresh within a minute is refused (protects Omni rate limits)
    assert client.post("/api/stats/refresh", headers=auth).json()["started"] is False
    assert client.get("/api/stats?period=month").status_code == 400


def test_since_added_drops_a_previous_owners_activity():
    from dashboard.stats import since_added

    added = datetime(2026, 10, 22, 19, 21, tzinfo=UTC).timestamp()

    def trade(day, hour=10, price="100"):
        return {
            "status": "confirmed",
            "created_at": f"2026-10-{day:02d}T{hour:02d}:00:00+00:00",
            "price": price,
            "qty": "1",
        }

    def week(day, points):
        return {"start_window": datetime(2026, 10, day, tzinfo=UTC), "total_points": points}

    old = {
        "trades": [trade(14), trade(22, 9), trade(22, 21), trade(23)],
        "transfers": [
            {"created_at": "2026-10-20T10:00:00+00:00"},
            {"created_at": "2026-10-23T10:00:00+00:00"},
        ],
        "points": [week(8, "9.1"), week(15, "8.2"), week(22, "1.3"), week(29, "0.4")],
    }
    out = since_added(old, added)
    assert [t["created_at"][:13] for t in out["trades"]] == ["2026-10-22T21", "2026-10-23T10"]
    assert len(out["transfers"]) == 1
    # weeks before adding dropped; the week of adding had the old owner's trade (22.10 09:00)
    assert [p["total_points"] for p in out["points"]] == ["0.4"]

    fresh = {"trades": [trade(22, 21)], "transfers": [], "points": [week(22, "0.2")]}
    assert since_added(fresh, added)["points"] == fresh["points"]  # first week counts in full
    assert since_added(old, None) is old
    # a small test trade before adding (<= 5 % of the week's volume) keeps the week
    tested = {
        "trades": [trade(22, 9, "4"), trade(22, 21), trade(23)],
        "transfers": [],
        "points": [week(22, "0.3")],
    }
    assert since_added(tested, added)["points"] == tested["points"]


def test_rows_are_cached_until_history_changes(client, auth, monkeypatch):
    svc = client.app.state.svc.stats
    built = []
    real = svc._build_rows
    monkeypatch.setattr(
        svc, "_build_rows", lambda period, since=None: built.append(period) or real(period, since)
    )
    for _ in range(3):
        assert client.get("/api/stats?period=week", headers=auth).json()["period"] == "week"
        assert client.get("/api/stats?period=day", headers=auth).json()["period"] == "day"
    assert sorted(built) == ["day", "week"]  # built once each, not on every request
    svc.updated_at = (svc.updated_at or 0) + 1  # a history refresh finished
    client.get("/api/stats?period=day", headers=auth)
    assert sorted(built) == ["day", "day", "week", "week"]


def test_test_segment_splits_at_the_test_start():
    start = datetime(2026, 9, 29, 11, 30, tzinfo=UTC).timestamp()
    rows = aggregate(HISTORY, "day", {"acc1": start})
    seg = {(r["period"], r["segment"]): r for r in rows}
    # 29.09: the 10:00 trade and nothing else before 11:30 is main; the 11:00 trade too
    assert seg[("2026-09-29", "main")]["volume"] == "300"
    assert seg[("2026-09-29", "test")]["burn"] == "0.35"  # 12:00 and 13:00 transfers
    assert seg[("2026-09-30", "test")]["volume"] == "50"
    assert ("2026-09-30", "main") not in seg
    # totals are the same as without a test: nothing is lost, only labelled
    plain = aggregate(HISTORY, "day")
    for col in ("volume", "burn"):
        assert sum(float(r[col]) for r in rows) == pytest.approx(sum(float(r[col]) for r in plain))


def test_weekly_points_go_to_the_segment_with_more_volume():
    start = datetime(2026, 9, 29, 11, 30, tzinfo=UTC).timestamp()
    rows = aggregate(HISTORY, "week", {"acc1": start})
    pts = {r["segment"]: r["points"] for r in rows}
    assert pts == {"main": "7.5", "test": None}  # main 300 vs test 50 that week


def test_moving_to_tests_and_reset(client, auth):
    a = add_account(client, auth, 1)["id"]
    b = add_account(client, auth, 2)["id"]
    gid = client.post("/api/groups", json={"name": "t1"}, headers=auth).json()["id"]
    client.put(f"/api/groups/{gid}/members", json={"account_ids": [a, b]}, headers=auth)
    store = client.app.state.svc.store
    assert store.test_since_by_account() == {}
    client.post("/api/groups/section", json={"group_ids": [gid], "section": "test"}, headers=auth)
    first = store.test_since_by_account()
    assert set(first) == {"acc1", "acc2"}
    r = client.post("/api/groups/test-reset", json={"group_ids": [gid]}, headers=auth)
    assert r.status_code == 200 and r.json()["reset"] == ["t1"]
    assert store.test_since_by_account()["acc1"] >= first["acc1"]
    # moving it to the tests again keeps the start; back to main: everything is main again
    client.post("/api/groups/section", json={"group_ids": [gid], "section": "test"}, headers=auth)
    client.post("/api/groups/section", json={"group_ids": [gid], "section": "main"}, headers=auth)
    assert store.test_since_by_account() == {}
    assert (
        client.post("/api/groups/test-reset", json={"group_ids": [gid]}, headers=auth).status_code
        == 400
    )


def test_deposit_and_withdrawal_fees_are_kept_apart():
    h = {
        "acc1": {
            "trades": [trade("2026-10-29T10:00:00Z", "100", "1")],
            "transfers": [
                transfer("2026-10-29T10:05:00Z", "-0.20"),
                {
                    **transfer("2026-10-29T11:00:00Z", "-0.1", kind="fee"),
                    "fee_type": "withdrawal",
                    "id": "f1",
                },
                {
                    **transfer("2026-10-29T12:00:00Z", "-0.1", kind="fee"),
                    "fee_type": "deposit",
                    "id": "f2",
                },
                transfer("2026-10-29T12:00:01Z", "180", kind="deposit"),
            ],
        }
    }
    (row,) = aggregate(h, "day")
    assert row["burn"] == "0.20"  # trading cost only
    assert row["move_fees"] == "0.2"  # rebalance cost, separate


def test_window_totals_and_tests_report(client, auth):
    from dashboard.stats import window_totals

    start = datetime(2026, 9, 29, 11, 30, tzinfo=UTC).timestamp()
    w = window_totals(HISTORY, ["acc1"], start)
    seg = [r for r in aggregate(HISTORY, "day", {"acc1": start}) if r["segment"] == "test"]
    for col in ("volume", "burn"):  # same as the test segment of aggregate()
        assert Decimal(w[col]) == sum(Decimal(r[col]) for r in seg)
    assert w["burn"] == "0.25"  # 0.30 + 0.05 lost, 0.10 won back
    assert window_totals(HISTORY, ["nobody"], start)["fills"] == 0
    # split by day: the pieces add up to the whole window
    cut = datetime(2026, 9, 30, tzinfo=UTC).timestamp()
    parts = [window_totals(HISTORY, ["acc1"], start, cut), window_totals(HISTORY, ["acc1"], cut)]
    assert sum(Decimal(x["volume"]) for x in parts) == Decimal(w["volume"])
    assert sum(x["fills"] for x in parts) == w["fills"]

    a = add_account(client, auth, 1)["id"]
    b = add_account(client, auth, 2)["id"]
    t = client.post("/api/groups", json={"name": "t1"}, headers=auth).json()["id"]
    m = client.post("/api/groups", json={"name": "m1"}, headers=auth).json()["id"]
    client.put(f"/api/groups/{t}/members", json={"account_ids": [a]}, headers=auth)
    client.put(f"/api/groups/{m}/members", json={"account_ids": [b]}, headers=auth)
    assert client.get("/api/stats/tests", headers=auth).json()["tests"] == []
    client.post("/api/groups/section", json={"group_ids": [t], "section": "test"}, headers=auth)
    (rep,) = client.get("/api/stats/tests", headers=auth).json()["tests"]
    assert rep["group"] == "t1" and rep["test"]["accounts"] == 1 and rep["main"]["accounts"] == 1
    (today,) = rep["days"]  # the test started just now: one (partial) day
    assert today["hours"] < 1 and today["test"]["fills"] == 0
    assert rep["session"] is None  # the test group is not running


def test_open_hedge_is_valued_at_one_mark():
    # legs synced minutes apart: the long saw 101, the short still 100 -> +$1 that is not real
    def pos(side, mark):
        return {
            "symbol": "XAUS",
            "side": side,
            "size": "1",
            "entry_price": "100",
            "mark_price": mark,
        }

    accounts = [
        {"last_sync": 1, "unrealized_pnl": "0", "positions": [pos("short", "100")]},
        {"last_sync": 2, "unrealized_pnl": "1", "positions": [pos("long", "101")]},
        {"last_sync": 3, "unrealized_pnl": "0", "positions": []},
    ]
    # at the latest mark (101) the short is -1: the hedge is flat, the +$1 was the error
    assert one_mark_upnl_error(accounts) == Decimal(1)
    assert one_mark_upnl_error([]) == 0


def test_a_group_counts_up_to_its_last_close_every_leg_has_loaded():
    # 05.11: g11 closed at 07:31:41; m89's history was loaded after that close, the other
    # legs' not yet -> the summary counted the losing leg alone (+$2 cost, gone an hour later)
    def h(synced, closes, fills=()):
        return {
            "synced_at": synced,
            "trades": [trade(_iso(ts), "100", "1") for ts in fills],
            "transfers": [transfer(_iso(ts), q) for ts, q in closes],
        }

    groups = {"g": ["a", "b"]}
    history = {
        "a": h(2000, [(1000, "-2.69"), (1900, "-1")], fills=[900, 1890]),  # sees the 1900 close
        "b": h(1500, [(1000, "2.18")], fills=[900]),  # loaded before it
    }
    until = complete_until(groups, history)
    assert until == {"a": 1500, "b": 1500}  # both up to what b has: never a's 1900 leg alone
    view = cut_history(history, until)
    assert [t["qty"] for t in view["a"]["transfers"]] == ["-2.69"]
    assert len(view["a"]["trades"]) == 1  # the 1890 fill belongs to the uncounted close
    # once b's history has the 1900 close too, both legs count
    history["b"] = h(2000, [(1000, "2.18"), (1900, "1.1")], fills=[900, 1890])
    assert complete_until(groups, history) == {"a": 2000, "b": 2000}
    # a trade still open (entry fills after the last close): it waits for its close
    history["a"]["trades"].append(trade(_iso(1950), "100", "1"))
    until = complete_until(groups, history)
    assert until["a"] == 1900 + 30
    assert all(_ts_of(t) <= 1930 for t in cut_history(history, until)["a"]["trades"])


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _ts_of(t) -> float:
    return datetime.fromisoformat(t["created_at"]).timestamp()


def test_worker_deltas_check_the_ledger_figure():
    from types import SimpleNamespace

    from dashboard.stats import check_line, worker_deltas

    rows = [
        {"ts": 100, "worker": "g1", "message": "Δ -0.20 ~ m1 +1 | m2 -1.2; Total P/L: -0.20"},
        {"ts": 200, "worker": "g1", "message": "Δ -0.30 ~ ..."},
        {"ts": 900, "worker": "g1", "message": "Δ -0.40 ~ ..."},  # not in the figure yet
    ]
    db = SimpleNamespace(all=lambda _sql, _p: rows)
    check = worker_deltas(db, 0, {"m1": 300, "m2": 300}, {"g1": ["m1", "m2"]})
    assert check == (Decimal("0.50"), 2)
    assert check_line(0.5, check).endswith("✓")
    assert "⚠" in check_line(2.5, check)


async def test_price_sampler_writes_the_workers_file(tmp_path):
    import json as _json
    from types import SimpleNamespace

    from dashboard.prices import PriceSampler

    class Store:
        def current_version(self):
            return {"profiles": {"a": {"symbols": ["XAUS", "US30S"]}, "b": {"symbols": ["XAUS"]}}}

        def list_accounts(self):
            return [{"id": 1, "enabled": True, "registered": True}]

        def account_secrets(self, _id):
            return SimpleNamespace(proxy=None)

    class Gateway:
        async def price(self, _acc, symbol):
            return Decimal("4000.5") if symbol == "XAUS" else None  # US30S: no quote

    bus = SimpleNamespace(add_secret=lambda _s: None, clean=str)
    path = tmp_path / "prices.json"
    sampler = PriceSampler(cast(Any, Store()), cast(Any, Gateway()), cast(Any, bus), path)
    assert sampler.symbols() == ["US30S", "XAUS"]
    await sampler.sample()
    data = _json.loads(path.read_text())
    assert list(data["prices"]) == ["XAUS"] and data["prices"]["XAUS"][0][1] == "4000.5"
    # a restart keeps the history
    again = PriceSampler(cast(Any, Store()), cast(Any, Gateway()), cast(Any, bus), path)
    assert len(again.prices["XAUS"]) == 1


def test_trading_day_runs_from_the_daily_break():
    from datetime import timedelta

    from dashboard.stats import _day_label, day_start

    def cet(day, hour, minute):  # November: CET = UTC+1
        return datetime(2026, 11, day, hour, minute, tzinfo=UTC) - timedelta(hours=1)

    assert _day_label(cet(5, 23, 29)) == "2026-11-05"
    assert _day_label(cet(5, 23, 31)) == "2026-11-06"  # after the break: the next day
    assert _day_label(cet(6, 0, 30)) == "2026-11-06"  # the night session is not cut in two
    assert day_start(cet(6, 10, 0).timestamp()) == cet(5, 23, 30).timestamp()
    assert day_start(cet(5, 23, 45).timestamp()) == cet(5, 23, 30).timestamp()
    # summer time: still 23:30 local (CEST = UTC+2)
    assert _day_label(datetime(2026, 7, 1, 21, 31, tzinfo=UTC)) == "2026-07-02"


async def test_daily_recap_once_when_the_farm_is_flat():
    from types import SimpleNamespace

    from dashboard.daily_report import SETTING, DailyReporter

    settings: dict = {}
    db = SimpleNamespace(
        get_setting=lambda k, d=None: settings.get(k, d),
        set_setting=lambda k, v: settings.__setitem__(k, v),
        all=lambda _sql, _p: [],
    )
    positions = [[{"symbol": "US30S"}]]
    store = SimpleNamespace(
        list_accounts=lambda: [{"name": "a", "positions": positions[0]}],
        list_groups=lambda: [],
    )

    async def refresh(force=False):
        pass

    stats = SimpleNamespace(groups=lambda: {"a": ["a"]}, view={}, complete={}, refresh=refresh)
    sent: list[str] = []
    notifier = SimpleNamespace(
        config=lambda: {"configured": True, "enabled": True}, enqueue=sent.append
    )
    r = DailyReporter(cast(Any, db), cast(Any, store), cast(Any, stats), cast(Any, notifier))
    t = datetime(2026, 11, 5, 22, 40, tzinfo=UTC).timestamp()  # 23:40 CET
    assert await r.check(t) is False and settings[SETTING] == "2026-11-05"  # first run: no backlog
    settings[SETTING] = "2026-11-04"
    assert await r.check(t) is False  # positions still open: wait
    positions[0] = []
    assert await r.check(t) is True and "Підсумок дня 05.11" in sent[0]
    assert await r.check(t + 600) is False  # once per day


def test_test_groups_get_their_own_recap():
    from types import SimpleNamespace

    from dashboard.daily_report import recap, recap_tests

    ts = datetime(2026, 11, 6, 12, 0, tzinfo=UTC).timestamp()
    events: list[dict[str, Any]] = [
        {"ts": ts, "worker": "g01", "message": "Δ -0.20 ~ a +1"},
        {"ts": ts, "worker": "g07", "message": "Δ -1.10 ~ t +1"},
        {"ts": ts, "worker": "g07", "message": "Trade UNI: total = 6273.20"},
        {"ts": ts, "worker": "g07", "message": "Trade LINK: total = 6000"},
        {"ts": ts, "worker": "g07", "message": "Trade UNI: total = 6100"},
    ]

    def all_(sql, params):
        start, end = params[0], (params[1] if len(params) > 1 else float("inf"))
        rows = [e for e in events if start <= e["ts"] < end]
        if "Δ" in sql:
            return [e for e in rows if e["message"].startswith("Δ")]
        if "Trade %" in sql:
            return [e for e in rows if e["message"].startswith("Trade ")]
        return []

    db = SimpleNamespace(all=all_)
    groups = [
        {"name": "g01", "section": "main", "created_at": 0, "accounts": [{"name": "a"}]},
        {
            "name": "g07",
            "section": "test",
            "test_since": ts - 3600,
            "profile": "TEST",
            "created_at": 0,
            "accounts": [{"name": "t"}],
        },
    ]
    store = SimpleNamespace(list_groups=lambda: groups)
    stats = SimpleNamespace(groups=lambda: {"g01": ["a"], "g07": ["t"]}, view={}, complete={})
    start, end = ts - 6 * 3600, ts + 6 * 3600
    main = recap(cast(Any, db), cast(Any, store), cast(Any, stats), start, end)
    assert "основні групи" in main and "угод 1" in main
    test = recap_tests(cast(Any, db), cast(Any, store), cast(Any, stats), start, end)
    assert test is not None and "g07" in test and "профіль TEST" in test
    assert "Тікери: LINK 1, UNI 2" in test
    groups[1]["section"] = "main"
    assert recap_tests(cast(Any, db), cast(Any, store), cast(Any, stats), start, end) is None


def test_skew_rows_sum_the_lean_per_period_and_group():
    from types import SimpleNamespace

    from dashboard.stats import StatsService, day_label

    ts = 1795500000.0
    msgs = [
        (ts, "g01", "Trend skew result XAUS: short 0.01 · trend -0.8% · move -0.2% · P/L +0.7200"),
        (
            ts + 60,
            "g01",
            "Trend skew result XAUS: long 0.01 · trend +0.1% · move -0.1% · P/L -0.3000",
        ),
        (
            ts + 120,
            "g02",
            "Trend skew result US100S: long 0.001 · trend +0.1% · P/L +0.0500 · best +0.200% @5m",
        ),
        (ts, None, "Trend skew result X: P/L +9"),  # no worker: ignored
    ]
    db = SimpleNamespace(
        all=lambda sql, params=(): [{"ts": a, "worker": w, "message": m} for a, w, m in msgs]
    )
    fake = SimpleNamespace(store=SimpleNamespace(db=db))
    rows = StatsService.skew_rows(cast(Any, fake), "day")
    day = day_label(ts)
    assert rows == [
        {"period": day, "group": "g01", "trades": 2, "wins": 1, "pnl": "0.4200"},
        {"period": day, "group": "g02", "trades": 1, "wins": 1, "pnl": "0.0500"},
    ]


def test_spread_paid_against_the_mark_swaps_and_perps_apart():
    swap = {"instrument_type": "swap", "underlying": "XAUS"}
    perp = {"instrument_type": "perpetual_future", "underlying": "SUI"}
    fills = [
        {
            **trade("2026-11-19T10:00:00Z", "100.10", "2", id_="a"),
            "side": "buy",
            "mark_price": "100",
            "instrument": swap,
        },
        {
            **trade("2026-11-19T11:00:00Z", "99.80", "1", id_="b"),
            "side": "sell",
            "mark_price": "100",
            "instrument": perp,
        },
        # better than the mark: a negative spread
        {
            **trade("2026-11-19T12:00:00Z", "100.05", "1", id_="c"),
            "side": "sell",
            "mark_price": "100",
            "instrument": swap,
        },
        trade("2026-11-19T13:00:00Z", "50", "1", id_="d"),  # no mark: no spread
    ]
    (row,) = aggregate({"acc1": {"trades": fills, "transfers": []}}, "week")
    assert Decimal(row["spread_swap"]) == Decimal("0.15")  # 2 x 0.10 - 1 x 0.05
    assert Decimal(row["spread_perp"]) == Decimal("0.2")


def _week_row(week, account, points, swap, perp=0):
    return {
        "period": week,
        "account": account,
        "segment": "main",
        "points": None if points is None else str(points),
        "spread_swap": str(swap),
        "spread_perp": str(perp),
    }


def test_points_forecast_uses_only_the_weeks_before():
    w44, w45, w46, w47 = "W44 Oct08-Oct14", "W45 Oct15-Oct21", "W46 Oct22-Oct28", "W47 Oct29-Nov04"
    rows = [
        _week_row(w44, "a", 8, 100),
        _week_row(w44, "b", 8, 100),  # 0.08 points per $ of spread
        _week_row(w45, "a", 9, 100),
        _week_row(w45, "b", 9, 100),  # 0.09
        _week_row(w46, "a", 10, 100),
        _week_row(w46, "b", 10, 100),  # 0.10
        _week_row(w47, "a", None, 50),
        _week_row(w47, "b", None, 150),  # not awarded yet
        _week_row(w47, "c", None, 0),  # nothing paid: no row
    ]
    fc = {(f["period"], f["account"]): f for f in points_forecast(rows)}
    assert not any(w in (w44, w45) for w, _ in fc)  # fewer than two awarded weeks before them
    assert float(fc[(w46, "a")]["expected"]) == pytest.approx(8.5)  # W44-W45 only, not its own 10
    b = fc[(w47, "b")]
    assert float(b["expected"]) == pytest.approx(13.5)  # 150 x mean(0.08, 0.09, 0.10)
    assert (float(b["lo"]), float(b["hi"])) == (pytest.approx(12.0), pytest.approx(15.0))
    assert (w47, "c") not in fc


def test_points_forecast_weights_perp_spread_by_what_it_earned():
    rows = []
    for week in ("W44 Oct08-Oct14", "W45 Oct15-Oct21"):
        # a $ of perp spread earned half of a $ of swap spread
        rows += [
            _week_row(week, "a", 8, 100),
            _week_row(week, "b", 4, 0, 100),
            _week_row(week, "c", 6, 50, 50),
        ]
    rows.append(_week_row("W46 Oct22-Oct28", "a", None, 0, 100))
    (f,) = [f for f in points_forecast(rows) if f["period"] == "W46 Oct22-Oct28"]
    assert float(f["expected"]) == pytest.approx(4.0)  # 100 perp x 0.5 x 0.08


def test_before_added_is_what_since_added_drops():
    from dashboard.stats import before_added

    added = datetime(2026, 10, 22, 12, tzinfo=UTC).timestamp()

    def t(d, q):
        return {
            "status": "confirmed",
            "created_at": f"2026-{d}T10:00:00Z",
            "price": "100",
            "qty": q,
        }

    h = {
        "trades": [t("09-01", "10"), t("09-02", "-10"), t("10-25", "5")],
        "transfers": [
            {
                "status": "confirmed",
                "created_at": "2026-09-02T10:00:00Z",
                "transfer_type": "realized_pnl",
                "qty": "-3",
            },
            {
                "status": "confirmed",
                "created_at": "2026-09-02T10:00:00Z",
                "transfer_type": "funding",
                "qty": "1",
            },
            {
                "status": "confirmed",
                "created_at": "2026-09-01T09:00:00Z",
                "transfer_type": "fee",
                "qty": "-0.1",
            },
            {
                "status": "confirmed",
                "created_at": "2026-10-25T10:00:00Z",
                "transfer_type": "realized_pnl",
                "qty": "-9",
            },
        ],
        "points": [
            {"start_window": "2026-08-28T00:00:00Z", "total_points": "2.5"},
            {"start_window": "2026-10-23T00:00:00Z", "total_points": "1"},
        ],
    }
    r = before_added(h, added)
    assert r is not None
    assert r["fills"] == 2 and Decimal(r["volume"]) == 2000
    assert Decimal(r["cost"]) == Decimal("2.1") and Decimal(r["points"]) == Decimal("2.5")
    assert [w["points"] for w in r["weeks"]] == ["2.5"]
    assert before_added({"trades": h["trades"][2:], "transfers": [], "points": []}, added) is None


def test_prefarm_actual_cost(client, auth):
    assert client.get("/api/stats/prefarm").json()["actual"] is None
    r = client.put(
        "/api/stats/prefarm/actual", json={"cost": 260, "note": "Omni + Pacifica"}, headers=auth
    )
    assert r.status_code == 200
    a = client.get("/api/stats/prefarm").json()["actual"]
    assert a["cost"] == 260 and a["note"] == "Omni + Pacifica"
    assert (
        client.put("/api/stats/prefarm/actual", json={"cost": None}, headers=auth).status_code
        == 200
    )
    assert client.get("/api/stats/prefarm").json()["actual"] is None
    assert client.put("/api/stats/prefarm/actual", json={"cost": 1}).status_code in (401, 403)
