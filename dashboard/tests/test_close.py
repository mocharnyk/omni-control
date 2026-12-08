# 9 Close position · 10 Close all (confirmation, stop-first, verification, progress)
import time

from .conftest import add_account, make_group
from .test_workers import group_status, wait_for


def run_job(client, job_id, timeout=15):
    return wait_for(
        lambda: (j := client.get(f"/api/jobs/{job_id}").json())["status"] != "running" and j,
        timeout=timeout,
    )


def test_close_single_account_verified(client, auth, gateway):
    acc = add_account(client, auth, 1)
    gateway.positions["acc1"] = 2
    r = client.post(
        "/api/close", json={"account_ids": [acc["id"]], "confirm": "CLOSE"}, headers=auth
    )
    assert r.status_code == 200
    job = run_job(client, r.json()["id"])
    assert job["status"] == "done" and job["items"][0]["state"] == "ok"
    assert "0 positions" in job["items"][0]["detail"]
    assert gateway.close_calls == ["acc1"]


def test_close_reports_failure_when_positions_remain(client, auth, gateway):
    acc = add_account(client, auth, 1)
    gateway.positions["acc1"] = 1
    gateway.sticky.add("acc1")
    r = client.post(
        "/api/close", json={"account_ids": [acc["id"]], "confirm": "CLOSE"}, headers=auth
    )
    job = run_job(client, r.json()["id"], timeout=30)
    assert job["status"] == "failed"
    assert job["items"][0]["state"] == "failed" and "still open" in job["items"][0]["detail"]
    assert len(gateway.close_calls) >= 2  # retried before giving up


def test_close_all_requires_typed_confirmation(client, auth):
    add_account(client, auth, 1)
    for confirm in ("", "close all", "CLOSE"):
        r = client.post("/api/close", json={"all": True, "confirm": confirm}, headers=auth)
        assert r.status_code == 400


def test_close_all_preview(client, auth, gateway):
    ids = [add_account(client, auth, i)["id"] for i in range(2)]
    gateway.positions["acc0"] = 1
    for i in ids:
        client.post(f"/api/accounts/{i}/sync", headers=auth)
    p = client.post("/api/close/preview", json={"all": True}).json()
    assert len(p["accounts"]) == 2
    assert p["open_positions"] == 1
    assert float(p["total_balance"]) == 400.0
    assert p["strategy"]["leverage"] == 10


def test_close_all_stops_workers_first_and_verifies(client, auth, gateway):
    ids = [add_account(client, auth, i)["id"] for i in range(4)]
    g1 = make_group(client, auth, "g1", ids[:2])["id"]
    make_group(client, auth, "g2", ids[2:])
    client.post("/api/workers/start", json={"group_ids": [g1], "confirm": True}, headers=auth)
    wait_for(lambda: group_status(client, g1)["status"] == "running")
    for name in ("acc0", "acc1", "acc2", "acc3"):
        gateway.positions[name] = 1

    p = client.post("/api/close/preview", json={"all": True}).json()
    assert [g["name"] for g in p["running_groups"]] == ["g1"]

    r = client.post("/api/close", json={"all": True, "confirm": "CLOSE ALL"}, headers=auth)
    assert r.status_code == 200
    job = run_job(client, r.json()["id"])
    assert job["status"] == "done"
    assert job["stopped_groups"] == ["g1"]
    assert job["ok"] == 4 and job["failed"] == 0
    assert group_status(client, g1)["status"] == "stopped"
    assert sorted(gateway.close_calls) == ["acc0", "acc1", "acc2", "acc3"]
    assert all(v == 0 for v in gateway.positions.values())


def test_start_blocked_while_closing(client, auth, gateway):
    ids = [add_account(client, auth, i)["id"] for i in range(2)]
    gid = make_group(client, auth, "g", ids)["id"]
    gateway.positions["acc0"] = 1
    gateway.sticky.add("acc0")  # keeps the close job busy (verification retries)
    r = client.post("/api/close", json={"account_ids": ids, "confirm": "CLOSE"}, headers=auth)
    time.sleep(0.3)
    started = client.post(
        "/api/workers/start", json={"group_ids": [gid], "confirm": True}, headers=auth
    ).json()
    assert started[0]["result"] == "error" and "CLOSE" in started[0]["error"]
    run_job(client, r.json()["id"], timeout=30)


def test_orphaned_positions_on_overview(client, auth, gateway):
    acc = add_account(client, auth, 1)
    gateway.positions["acc1"] = 1
    client.post(f"/api/accounts/{acc['id']}/sync", headers=auth)
    ov = client.get("/api/overview").json()
    assert ov["orphans"] == [{"id": acc["id"], "name": "acc1", "positions": 1}]
    assert ov["open_positions"] == 1
    assert ov["total_balance"] == "200"
