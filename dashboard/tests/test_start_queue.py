# START with an interval: groups start one by one in the background; STOP / cancel removes pending.
import time

from .test_workers import group_status, setup_groups, wait_for


def groups_by_name(client):
    return {g["name"]: g for g in client.get("/api/groups").json()}


def test_queue_starts_groups_one_by_one(client, auth):
    gids = setup_groups(client, auth, n_groups=3)
    pm = client.app.state.svc.pm
    result = client.portal.call(lambda: pm.queue_start(gids, 1))
    assert [r["result"] for r in result] == ["queued"] * 3
    wait_for(lambda: all(group_status(client, g)["status"] == "running" for g in gids), timeout=20)
    started = [group_status(client, g)["started_at"] for g in gids]
    assert started == sorted(started)
    assert started[2] - started[0] >= 1.8  # ~1 s apart
    assert pm.queued == {}
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_api_queue_and_cancel(client, auth):
    gids = setup_groups(client, auth, n_groups=3)
    r = client.post(
        "/api/workers/start",
        json={"group_ids": gids, "confirm": True, "interval_sec": 300},
        headers=auth,
    ).json()
    assert [x["result"] for x in r] == ["queued"] * 3
    assert r[1]["at"] - r[0]["at"] == 300 and r[2]["at"] - r[0]["at"] == 600
    wait_for(
        lambda: group_status(client, gids[0])["status"] == "running"
    )  # first one starts at once
    pending = groups_by_name(client)
    assert (
        pending["g1"]["queued_at"]
        and pending["g2"]["queued_at"]
        and pending["g0"]["queued_at"] is None
    )

    # a second queue while one is pending is refused
    again = client.post(
        "/api/workers/start",
        json={"group_ids": gids, "confirm": True, "interval_sec": 300},
        headers=auth,
    )
    assert again.status_code == 409

    assert client.post("/api/workers/queue/cancel", headers=auth).json()["cancelled"] == 2
    time.sleep(0.3)
    assert all(g["queued_at"] is None for g in groups_by_name(client).values())
    assert group_status(client, gids[1])["status"] == "stopped"
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_stop_removes_group_from_queue(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    client.post(
        "/api/workers/start",
        json={"group_ids": gids, "confirm": True, "interval_sec": 120},
        headers=auth,
    )
    wait_for(lambda: groups_by_name(client)["g1"]["queued_at"] is not None)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)
    assert groups_by_name(client)["g1"]["queued_at"] is None
    assert any("start queue" in e["message"] for e in client.get("/api/events").json())
