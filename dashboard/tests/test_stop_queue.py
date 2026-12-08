# STOP with an interval: running groups stop one by one; START again / cancel keeps a group trading.
import time

from .test_workers import group_status, setup_groups, wait_for


def start_all(client, auth, gids):
    client.post("/api/workers/start", json={"group_ids": gids, "confirm": True}, headers=auth)
    wait_for(lambda: all(group_status(client, g)["status"] == "running" for g in gids), timeout=20)


def by_id(client):
    return {g["id"]: g for g in client.get("/api/groups").json()}


def test_queue_stops_groups_one_by_one(client, auth):
    gids = setup_groups(client, auth, n_groups=3)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    result = client.portal.call(lambda: pm.queue_stop(gids, 1))
    assert [r["result"] for r in result] == ["queued"] * 3
    wait_for(lambda: all(group_status(client, g)["status"] == "stopped" for g in gids), timeout=30)
    stopped = [group_status(client, g)["stopped_at"] for g in gids]
    assert stopped == sorted(stopped) and stopped[2] - stopped[0] >= 1.5
    assert pm.stop_queued == {}


def test_api_stop_queue_and_cancel(client, auth):
    gids = setup_groups(client, auth, n_groups=3)
    start_all(client, auth, gids)
    r = client.post(
        "/api/workers/stop", json={"group_ids": gids, "interval_sec": 300}, headers=auth
    ).json()
    assert [x["result"] for x in r] == ["queued"] * 3
    wait_for(lambda: group_status(client, gids[0])["status"] == "stopped")
    groups = by_id(client)
    assert groups[gids[1]]["stop_queued_at"] and groups[gids[2]]["stop_queued_at"]
    assert (
        client.post(
            "/api/workers/stop", json={"group_ids": gids, "interval_sec": 300}, headers=auth
        ).status_code
        == 409
    )
    assert client.post("/api/workers/stop-queue/cancel", headers=auth).json()["cancelled"] == 2
    time.sleep(0.3)
    assert group_status(client, gids[1])["status"] == "running"  # keeps trading
    assert all(g["stop_queued_at"] is None for g in by_id(client).values())
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_start_again_removes_group_from_stop_queue(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    client.post("/api/workers/stop", json={"group_ids": gids, "interval_sec": 120}, headers=auth)
    wait_for(lambda: by_id(client)[gids[1]]["stop_queued_at"] is not None)
    client.post("/api/workers/start", json={"group_ids": [gids[1]], "confirm": True}, headers=auth)
    assert by_id(client)[gids[1]]["stop_queued_at"] is None
    assert any("stop queue" in e["message"] for e in client.get("/api/events").json())
    client.post("/api/workers/stop", json={"all": True}, headers=auth)
