# 5 Start · 6 Stop · 7 Restart · 8 Duplicate prevention · 11–13 Start/Stop/Restart all · 14 Crash recovery
import sys
import time

import pytest

from .conftest import add_account, make_group

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="graceful SIGINT path is POSIX-only")


def wait_for(fn, timeout=10.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("condition not met in time")


def group_status(client, gid):
    return next(g for g in client.get("/api/groups").json() if g["id"] == gid)


def setup_groups(client, auth, n_groups=1):
    gids = []
    for g in range(n_groups):
        ids = [add_account(client, auth, g * 2 + i)["id"] for i in range(2)]
        gids.append(make_group(client, auth, f"g{g}", ids)["id"])
    return gids


def start(client, auth, gids, confirm=True):
    return client.post(
        "/api/workers/start", json={"group_ids": gids, "confirm": confirm}, headers=auth
    )


def test_start_requires_confirmation_and_valid_group(client, auth):
    (gid,) = setup_groups(client, auth)
    assert start(client, auth, [gid], confirm=False).status_code == 400
    one = add_account(client, auth, 9)["id"]
    lonely = make_group(client, auth, "lonely", [one])["id"]
    r = start(client, auth, [lonely])
    assert r.json()[0]["result"] == "error" and "2 enabled accounts" in r.json()[0]["error"]


def test_start_preview_summary(client, auth):
    (gid,) = setup_groups(client, auth)
    r = client.post("/api/workers/preview", json={"group_ids": [gid]}).json()
    g = r["groups"][0]
    assert r["valid"] and r["worker_count"] == 1
    assert g["strategy"]["leverage"] == 10 and g["strategy"]["symbols"] == [
        "US100S",
        "US500S",
        "XAUS",
        "XAGS",
    ]
    assert [a["name"] for a in g["accounts"]] == ["acc0", "acc1"]
    assert all(a["proxy"] and "pw-secret" not in a["proxy"] for a in g["accounts"])


def test_start_stop_worker(client, auth, monkeypatch, tmp_path):
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("FAKE_WORKER_MODE", "run")
    monkeypatch.setenv("FAKE_WORKER_MARKER", str(marker))
    (gid,) = setup_groups(client, auth)
    r = start(client, auth, [gid]).json()
    assert r[0]["result"] == "started"
    wait_for(lambda: group_status(client, gid)["status"] == "running")
    wait_for(lambda: marker.exists() and "start" in marker.read_text())
    assert "acc0,acc1" in marker.read_text()  # rendered config holds exactly the group accounts

    r = client.post("/api/workers/stop", json={"group_ids": [gid]}, headers=auth).json()
    assert r[0]["result"] == "stopped"
    g = group_status(client, gid)
    assert g["status"] == "stopped" and g["pid"] is None


@POSIX
def test_stop_uses_engine_cleanup(client, auth, monkeypatch, tmp_path):
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("FAKE_WORKER_MARKER", str(marker))
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    wait_for(lambda: marker.exists())
    client.post("/api/workers/stop", json={"group_ids": [gid]}, headers=auth)
    assert "cleanup" in marker.read_text()  # SIGINT → engine close path ran
    assert group_status(client, gid)["exit_code"] == 0


@POSIX
def test_stop_timeout_kills_hung_worker(client, auth, monkeypatch, settings):
    monkeypatch.setenv("FAKE_WORKER_MODE", "hang")
    settings.stop_timeout_sec = 1
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    wait_for(lambda: group_status(client, gid)["status"] == "running")
    time.sleep(0.5)
    r = client.post("/api/workers/stop", json={"group_ids": [gid]}, headers=auth).json()
    assert r[0]["result"] == "killed"
    assert "verify positions" in group_status(client, gid)["last_error"]


def test_duplicate_worker_prevention(client, auth, monkeypatch, tmp_path):
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("FAKE_WORKER_MARKER", str(marker))
    (gid,) = setup_groups(client, auth)
    first = start(client, auth, [gid]).json()[0]
    second = start(client, auth, [gid]).json()[0]
    assert first["result"] == "started"
    assert second["result"] == "already_running" and second["pid"] == first["pid"]
    r = start(client, auth, [gid, gid]).json()  # duplicates in one request are collapsed
    assert len(r) == 1 and r[0]["result"] == "already_running"
    time.sleep(0.5)
    assert marker.read_text().count("start ") == 1
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_membership_locked_while_running(client, auth):
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    wait_for(lambda: group_status(client, gid)["status"] == "running")
    extra = add_account(client, auth, 7)["id"]
    r = client.put(f"/api/groups/{gid}/members", json={"account_ids": [extra]}, headers=auth)
    assert r.status_code == 409
    acc0 = next(a for a in client.get("/api/accounts").json() if a["name"] == "acc0")
    assert (
        client.patch(
            f"/api/accounts/{acc0['id']}", json={"enabled": False}, headers=auth
        ).status_code
        == 409
    )
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_restart_worker(client, auth):
    (gid,) = setup_groups(client, auth)
    pid1 = start(client, auth, [gid]).json()[0]["pid"]
    r = client.post(
        "/api/workers/restart", json={"group_ids": [gid], "confirm": True}, headers=auth
    ).json()
    assert r[0]["result"] == "started" and r[0]["pid"] != pid1
    assert group_status(client, gid)["status"] == "running"
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_start_stop_restart_all(client, auth):
    gids = setup_groups(client, auth, n_groups=3)
    r = client.post("/api/workers/start", json={"all": True, "confirm": True}, headers=auth).json()
    assert sorted(x["group_id"] for x in r) == sorted(gids)
    assert all(x["result"] == "started" for x in r)
    ov = client.get("/api/overview").json()
    assert ov["workers_active"] == 3

    r = client.post(
        "/api/workers/restart", json={"all": True, "confirm": True}, headers=auth
    ).json()
    assert len(r) == 3 and all(x["result"] == "started" for x in r)

    r = client.post("/api/workers/stop", json={"all": True}, headers=auth).json()
    assert all(x["result"] in ("stopped", "killed") for x in r)
    assert all(g["status"] == "stopped" for g in client.get("/api/groups").json())


def test_crash_recovery_with_limit(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_WORKER_MODE", "crash")
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    # crash → backoff (1s) → restart → crash → backoff (2s) → restart → crash → limit reached
    wait_for(
        lambda: any(
            "Restart limit reached" in e["message"] for e in client.get("/api/events").json()
        ),
        timeout=20,
    )
    g = group_status(client, gid)
    assert g["status"] == "error"
    assert g["exit_code"] == 3
    assert "boom from fake worker" in g["last_error"]
    crashed = client.get("/api/events?event=worker_crashed").json()
    assert len(crashed) >= 3


def test_engine_exit0_is_error_without_restart(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_WORKER_MODE", "exit0")
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    wait_for(lambda: group_status(client, gid)["status"] == "error")
    time.sleep(1.5)
    g = group_status(client, gid)
    assert g["status"] == "error" and g["exit_code"] == 0
    assert not any(e["event"] == "worker_restart" for e in client.get("/api/events").json())


def test_stop_cancels_pending_auto_restart(client, auth, monkeypatch, settings):
    settings.restart_backoff_sec = 5
    monkeypatch.setenv("FAKE_WORKER_MODE", "crash")
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    wait_for(lambda: group_status(client, gid)["status"] == "backoff")
    client.post("/api/workers/stop", json={"group_ids": [gid]}, headers=auth)
    assert group_status(client, gid)["status"] == "stopped"
    time.sleep(0.5)
    assert group_status(client, gid)["status"] == "stopped"


def test_worker_log_is_redacted(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_WORKER_MODE", "leak")
    (gid,) = setup_groups(client, auth)
    start(client, auth, [gid])
    lines = wait_for(
        lambda: [
            ln for ln in client.get(f"/api/workers/{gid}/log").json()["lines"] if "API error" in ln
        ]
    )
    assert "ab" * 32 not in lines[0] and "secretpw" not in lines[0]
    events = client.get("/api/events").json()
    assert not any("secretpw" in e["message"] or "ab" * 32 in e["message"] for e in events)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)
