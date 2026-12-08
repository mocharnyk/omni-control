# Operator-initiated deposits: planning, confirmation, sequential execution, no automatic retries.
from decimal import Decimal

import pytest

from dashboard.deposits import plan_amount

from .conftest import add_account, make_key
from .test_workers import wait_for


@pytest.mark.parametrize(
    ("mode", "value", "exchange", "wallet", "amount", "status"),
    [
        ("target", "200", "50", "500", "150", "deposit"),
        ("target", "200", "250", "500", "0", "баланс уже ≥ цілі"),
        ("target", "200", "50", "100", "100", "частково: на гаманці менше, ніж потрібно"),
        ("amount", "75.555", "0", "500", "75.55", "deposit"),
        ("amount", "5", "0", "500", "0", "сума менша за мінімум $10"),
        ("amount", "50", "0", "3", "0", "на гаманці менше $10"),
    ],
)
def test_plan_amount(mode, value, exchange, wallet, amount, status):
    got, why = plan_amount(
        mode,
        Decimal(value).quantize(Decimal("0.01"), rounding="ROUND_DOWN"),
        Decimal(exchange),
        Decimal(wallet),
    )
    assert (got, why) == (Decimal(amount), status)


def setup(client, auth, gateway, n=2, wallet="300"):
    ids = [add_account(client, auth, i)["id"] for i in range(n)]
    for i in range(n):
        gateway.wallets[f"acc{i}"] = Decimal(wallet)
    client.app.state.svc.deposits.spacing = (0, 0)
    return ids


def run(client, auth, body):
    r = client.post("/api/deposits", json=body, headers=auth)
    assert r.status_code == 200, r.text
    return wait_for(
        lambda: (j := client.get(f"/api/jobs/{r.json()['id']}").json())["status"] != "running" and j
    )


def test_preview_plans_top_up(client, auth, gateway):
    ids = setup(client, auth, gateway)  # exchange balance 200 (fake), wallet 300
    p = client.post(
        "/api/deposits/preview",
        json={"account_ids": ids, "mode": "target", "value": "250"},
        headers=auth,
    ).json()
    assert [r["amount"] for r in p["rows"]] == ["50.00", "50.00"]
    assert p["total"] == "100.00" and p["count"] == 2
    assert gateway.deposits == []  # preview never sends anything


def test_deposit_requires_typed_confirmation(client, auth, gateway):
    ids = setup(client, auth, gateway)
    for confirm in ("", "deposit", "CLOSE"):
        r = client.post(
            "/api/deposits",
            json={"account_ids": ids, "value": "250", "confirm": confirm},
            headers=auth,
        )
        assert r.status_code == 400
    assert gateway.deposits == []


def test_deposit_runs_sequentially(client, auth, gateway):
    ids = setup(client, auth, gateway)
    job = run(
        client, auth, {"account_ids": ids, "mode": "amount", "value": "40", "confirm": "DEPOSIT"}
    )
    assert job["status"] == "done" and job["ok"] == 2
    assert gateway.deposits == [("acc0", Decimal("40.00")), ("acc1", Decimal("40.00"))]
    events = client.get("/api/events?event=deposit").json()
    assert any("confirmed" in e["message"] for e in events)


def test_failure_stops_queue_without_retry(client, auth, gateway):
    ids = setup(client, auth, gateway, n=3)
    gateway.deposit_fail.add("acc1")
    job = run(
        client, auth, {"account_ids": ids, "mode": "amount", "value": "40", "confirm": "DEPOSIT"}
    )
    states = [i["state"] for i in job["items"]]
    assert states == ["ok", "failed", "skipped"]
    assert [name for name, _ in gateway.deposits] == ["acc0", "acc1"]  # acc1 tried once, acc2 never
    assert "стан невідомий" in job["items"][1]["detail"]
    assert make_key(1)[2:] not in str(job) and make_key(1)[2:] not in str(
        client.get("/api/events").json()
    )


def test_balance_rechecked_before_sending(client, auth, gateway):
    ids = setup(client, auth, gateway)
    gateway.wallets["acc1"] = Decimal("5")  # drained after the preview
    job = run(
        client, auth, {"account_ids": ids, "mode": "amount", "value": "40", "confirm": "DEPOSIT"}
    )
    assert [i["state"] for i in job["items"]] == ["ok", "skipped"]
    assert [name for name, _ in gateway.deposits] == ["acc0"]


def test_one_deposit_job_at_a_time(client, auth, gateway):
    ids = setup(client, auth, gateway)
    gateway.deposit_delay = 1.0
    body = {"account_ids": ids, "mode": "amount", "value": "40", "confirm": "DEPOSIT"}
    first = client.post("/api/deposits", json=body, headers=auth)
    assert first.status_code == 200
    wait_for(lambda: client.app.state.svc.deposits.busy)
    assert client.post("/api/deposits", json=body, headers=auth).status_code == 409
    wait_for(
        lambda: client.get(f"/api/jobs/{first.json()['id']}").json()["status"] != "running",
        timeout=15,
    )


def test_withdrawals_are_not_exposed(client, auth):
    for path in ("/api/withdraw", "/api/withdrawals", "/api/accounts/1/withdraw"):
        assert client.post(path, json={}, headers=auth).status_code in (404, 405)
