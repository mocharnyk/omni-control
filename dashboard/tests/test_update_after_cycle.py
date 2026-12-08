# "Update after the cycle": groups finish their trade (SIGUSR1), then restart with new settings,
# or — mode "update" — the dashboard restarts itself and starts the same groups again.
import os
import time

import pytest

from dashboard.process_manager import RESUME_KEY, UPDATE_EXIT_CODE

from .test_workers import group_status, setup_groups, wait_for

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGUSR1/SIGUSR2 are POSIX only")


def start_all(client, auth, gids):
    client.app.state.svc.pm.drain_min_age = 1.0  # fake worker installs its handlers at once
    client.app.state.svc.pm._cooldown_sec = lambda gid: 0.5  # the pause between trades
    client.post("/api/workers/start", json={"group_ids": gids, "confirm": True}, headers=auth)
    wait_for(lambda: all(group_status(client, g)["status"] == "running" for g in gids), timeout=20)
    return {g: group_status(client, g)["pid"] for g in gids}


def events(client):
    return [e["message"] for e in client.get("/api/events").json()]


def test_restart_mode_restarts_each_group_after_its_trade(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    pids = start_all(client, auth, gids)
    r = client.post(
        "/api/workers/update", json={"all": True, "mode": "restart"}, headers=auth
    ).json()
    assert [x["result"] for x in r] == ["draining", "draining"]
    wait_for(
        lambda: all(
            group_status(client, g)["status"] == "running"
            and group_status(client, g)["pid"] != pids[g]
            for g in gids
        ),
        timeout=20,
    )
    pm = client.app.state.svc.pm
    assert pm.draining == {} and pm.update_plan is None and pm.exit_code == 0
    msgs = events(client)
    assert sum("Started again with the current settings" in m for m in msgs) == 2
    assert any("Trade finished, stopped for the update" in m for m in msgs)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_restart_waits_the_pause_and_stop_cancels_it(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    pids = start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    pm._cooldown_sec = lambda gid: 3.0 if gid == gids[0] else 60.0
    client.post("/api/workers/update", json={"all": True, "mode": "restart"}, headers=auth)
    wait_for(lambda: all(g in pm.restart_at for g in gids), timeout=20)
    queued = {g["id"]: g["queued_at"] for g in client.get("/api/groups").json()}
    assert all(queued[g] for g in gids)  # shown as "in the queue" until it starts
    assert group_status(client, gids[0])["status"] == "stopped"  # no trade right after the drain
    client.post("/api/workers/stop", json={"group_ids": [gids[1]]}, headers=auth)
    wait_for(lambda: gids[1] not in pm.restart_at, timeout=5)
    wait_for(
        lambda: (
            group_status(client, gids[0])["status"] == "running"
            and group_status(client, gids[0])["pid"] != pids[gids[0]]
        ),
        timeout=20,
    )
    time.sleep(0.5)
    assert group_status(client, gids[1])["status"] == "stopped"
    assert any("Planned start after the update cancelled" in m for m in events(client))
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_update_mode_waits_for_all_then_restarts_dashboard(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_DRAIN_SEC", "8")
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    shutdowns: list[float] = []
    pm.request_shutdown = lambda: shutdowns.append(time.time())
    r = client.post(
        "/api/workers/update", json={"all": True, "mode": "update", "interval_sec": 0}, headers=auth
    )
    assert r.status_code == 200
    # no new START while the update waits
    r = client.post("/api/workers/start", json={"group_ids": gids, "confirm": True}, headers=auth)
    assert all(x["result"] == "error" and "оновлення" in x["error"] for x in r.json())
    status = client.get("/api/workers/update").json()
    assert status["plan"]["groups"] == gids and set(status["draining"]) == {str(g) for g in gids}
    wait_for(lambda: pm.exit_code == UPDATE_EXIT_CODE, timeout=20)
    wait_for(lambda: shutdowns, timeout=10)
    assert all(group_status(client, g)["status"] == "stopped" for g in gids)
    saved = client.app.state.svc.db.get_setting(RESUME_KEY)
    assert saved["groups"] == gids and saved["interval"] == 0
    assert client.get("/api/workers/update").json()["restarting"] is True
    assert client.post("/api/workers/update/cancel", headers=auth).status_code == 409

    # what the next dashboard process does at startup
    pm.exit_code, pm.update_plan = 0, None
    client.portal.call(pm.resume_after_update)
    wait_for(lambda: all(group_status(client, g)["status"] == "running" for g in gids), timeout=20)
    assert client.app.state.svc.db.get_setting(RESUME_KEY) is None  # only once
    assert any("Dashboard updated; starting again" in m for m in events(client))
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_stale_resume_is_not_started(client, auth):
    gids = setup_groups(client, auth, n_groups=1)
    svc = client.app.state.svc
    svc.db.set_setting(RESUME_KEY, {"groups": gids, "interval": 0, "at": time.time() - 7200})
    client.portal.call(svc.pm.resume_after_update)
    time.sleep(0.5)
    assert group_status(client, gids[0])["status"] == "stopped"
    assert any("groups are NOT started" in m for m in events(client))


def test_cancel_keeps_trading(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_DRAIN_SEC", "30")
    gids = setup_groups(client, auth, n_groups=2)
    pids = start_all(client, auth, gids)
    client.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
    assert client.get("/api/groups").json()[0]["draining"] == "update"
    assert client.post("/api/workers/update/cancel", headers=auth).json()["cancelled"] == 2
    time.sleep(1)
    for g in gids:
        st = group_status(client, g)
        assert st["status"] == "running" and st["pid"] == pids[g] and st["draining"] is None
    pm = client.app.state.svc.pm
    assert pm.update_plan is None and pm.exit_code == 0
    # START works again after the cancel (already running: no error)
    r = client.post("/api/workers/start", json={"group_ids": gids, "confirm": True}, headers=auth)
    assert all(x["result"] == "already_running" for x in r.json())
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_cancel_after_signal_keeps_trading(client, auth, monkeypatch):
    # SIGUSR1 already delivered: cancel must send SIGUSR2, or the worker drains and exits
    monkeypatch.setenv("FAKE_DRAIN_SEC", "2")
    gids = setup_groups(client, auth, n_groups=1)
    pids = start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    pm.request_shutdown = lambda: None
    client.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
    wait_for(lambda: (pm.draining.get(gids[0]) or {}).get("signalled"), timeout=10)
    time.sleep(0.5)  # the worker logs "Update requested" and starts its 2 s drain
    assert client.post("/api/workers/update/cancel", headers=auth).json()["cancelled"] == 1
    time.sleep(3)  # past the drain: without SIGUSR2 the worker would have exited
    st = group_status(client, gids[0])
    assert st["status"] == "running" and st["pid"] == pids[gids[0]] and st["draining"] is None
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_stop_during_update_excludes_group(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_DRAIN_SEC", "30")
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    pm.request_shutdown = lambda: None
    client.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
    client.post("/api/workers/stop", json={"group_ids": [gids[0]]}, headers=auth)
    wait_for(lambda: group_status(client, gids[0])["status"] == "stopped", timeout=20)
    assert pm.update_plan["groups"] == [gids[1]]  # the stopped group will not start again
    assert pm.exit_code == 0  # still waiting for the other one
    client.post("/api/workers/update/cancel", headers=auth)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_nothing_running_update_restarts_right_away(client, auth):
    gids = setup_groups(client, auth, n_groups=1)
    pm = client.app.state.svc.pm
    calls: list[int] = []
    pm.request_shutdown = lambda: calls.append(1)
    r = client.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
    assert [x["result"] for x in r.json()] == ["not_running"]
    assert pm.exit_code == UPDATE_EXIT_CODE
    wait_for(lambda: calls, timeout=10)
    assert client.app.state.svc.db.get_setting(RESUME_KEY)["groups"] == []
    assert gids


def test_fresh_worker_gets_the_signal_later(client, auth):
    gids = setup_groups(client, auth, n_groups=1)
    pids = start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    pm.drain_min_age = 3.0  # just started: SIGUSR1 must wait until its handler exists
    client.post("/api/workers/update", json={"all": True, "mode": "restart"}, headers=auth)
    time.sleep(0.8)
    st = group_status(client, gids[0])
    assert st["status"] == "running" and st["pid"] == pids[gids[0]] and st["draining"] == "restart"
    wait_for(lambda: group_status(client, gids[0])["pid"] not in (None, pids[gids[0]]), timeout=20)
    assert group_status(client, gids[0])["status"] == "running"
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_stop_after_cycle_leaves_groups_stopped(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    r = client.post(
        "/api/workers/update", json={"group_ids": [gids[0]], "mode": "stop"}, headers=auth
    ).json()
    assert [x["result"] for x in r] == ["draining"]
    assert client.get("/api/workers/update").json()["draining"] == {str(gids[0]): "stop"}
    wait_for(lambda: group_status(client, gids[0])["status"] == "stopped", timeout=20)
    time.sleep(3)  # no start after the drain
    st = group_status(client, gids[0])
    assert st["status"] == "stopped" and st["draining"] is None
    assert gids[0] not in pm.restart_at and gids[0] not in pm._after_drain
    assert group_status(client, gids[1])["status"] == "running"  # not asked: keeps trading
    assert pm.update_plan is None and pm.exit_code == 0
    assert any("stopped after the cycle" in m for m in events(client))
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_regroup_after_cycle_reforms_and_starts_the_new_groups(client, auth):
    gids = setup_groups(client, auth, n_groups=2)  # 2 groups of 2 accounts
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    r = client.post(
        "/api/workers/regroup-after-cycle",
        json={"max_size": 4, "method": "balance", "interval_sec": 0},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    assert [x["result"] for x in r.json()] == ["draining", "draining"]
    assert client.get("/api/workers/update").json()["regroup"]["groups"] == gids
    # both finish their trade -> one group of 4 -> it starts
    wait_for(lambda: pm.regroup_plan is None, timeout=30)
    groups = client.get("/api/groups").json()
    assert len(groups) == 1 and len(groups[0]["accounts"]) == 4
    wait_for(lambda: group_status(client, groups[0]["id"])["status"] == "running", timeout=20)
    msgs = events(client)
    assert any("stopped for the regroup" in m for m in msgs)
    assert any("Regroup after the cycle done" in m for m in msgs)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_regroup_after_cycle_cancel_starts_the_stopped_groups_again(client, auth, monkeypatch):
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    client.post(
        "/api/workers/regroup-after-cycle",
        json={"group_ids": gids, "max_size": 2, "method": "random", "interval_sec": 0},
        headers=auth,
    )
    # the first group finishes, the second is still trading: hold the regroup there
    wait_for(lambda: len(pm.regroup_plan.get("ran", [])) >= 1 or not pm.regroup_plan, timeout=20)
    if pm.regroup_plan is None:  # both finished before the cancel: regroup already done
        client.post("/api/workers/stop", json={"all": True}, headers=auth)
        return
    assert client.post("/api/workers/update/cancel", headers=auth).status_code == 200
    assert pm.regroup_plan is None
    wait_for(lambda: all(group_status(client, g)["status"] == "running" for g in gids), timeout=30)
    assert any("Regroup cancelled" in m for m in events(client))
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


async def _drain_withdraw(pm, ids, params):
    return pm.drain(ids, "withdraw", 0, regroup=params)


def test_withdraw_after_cycle_runs_the_hook_then_starts_the_groups(client, auth):
    import asyncio

    import pytest as _pytest

    from dashboard.process_manager import WorkerError

    gids = setup_groups(client, auth, n_groups=2)
    pids = start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    calls = []

    async def fake_withdraw(params, group_ids):
        calls.append(list(group_ids))
        await asyncio.sleep(1.5)  # the money moves: cancelling is refused meanwhile
        return group_ids

    pm.withdraw_hook = fake_withdraw
    res = client.portal.call(_drain_withdraw, pm, [gids[0]], {"amount": 10, "author": "t"})
    assert [x["result"] for x in res] == ["draining"]
    wait_for(lambda: calls, timeout=30)
    assert calls[0] == [gids[0]]
    with _pytest.raises(WorkerError):
        pm.cancel_drain()
    wait_for(
        lambda: (
            group_status(client, gids[0])["status"] == "running"
            and group_status(client, gids[0])["pid"] != pids[gids[0]]
        ),
        timeout=30,
    )
    assert pm.regroup_plan is None
    assert group_status(client, gids[1])["pid"] == pids[gids[1]]  # not touched
    assert any("Withdraw after the cycle done" in m for m in events(client))
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


async def _withdraw_now(pm, ids, params):
    return pm.withdraw_now(ids, 0, params)


def test_withdraw_now_stops_withdraws_and_starts_only_the_running_groups(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    pids = start_all(client, auth, gids[:1])  # gids[1] was stopped before: stays stopped
    pm = client.app.state.svc.pm
    calls = []

    async def fake_withdraw(params, group_ids):
        calls.append([pm.status(g)["status"] for g in group_ids])
        return group_ids

    pm.withdraw_hook = fake_withdraw
    res = client.portal.call(_withdraw_now, pm, gids, {"amount": 10, "author": "t"})
    assert [x["result"] for x in res] == ["stopping", "not_running"]
    wait_for(lambda: calls, timeout=30)
    assert calls[0] == ["stopped", "stopped"]  # the money moves only once all are stopped
    wait_for(
        lambda: (
            group_status(client, gids[0])["status"] == "running"
            and group_status(client, gids[0])["pid"] != pids[gids[0]]
        ),
        timeout=30,
    )
    import time as _t

    _t.sleep(1)
    assert group_status(client, gids[1])["status"] == "stopped"
    assert pm.regroup_plan is None
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


async def _withdraw_now_gap(pm, ids, params, gap):
    return pm.withdraw_now(ids, 0, params, gap)


def test_withdraw_now_stops_the_groups_one_by_one(client, auth):
    gids = setup_groups(client, auth, n_groups=2)
    start_all(client, auth, gids)
    pm = client.app.state.svc.pm
    stopped_at = {}

    async def fake_withdraw(params, group_ids):
        return group_ids

    orig = pm.stop

    async def timed_stop(g, **kw):
        r = await orig(g, **kw)
        stopped_at.setdefault(g, time.time())
        return r

    pm.stop = timed_stop
    pm.withdraw_hook = fake_withdraw
    client.portal.call(_withdraw_now_gap, pm, gids, {"amount": 10, "author": "t"}, 3)
    wait_for(lambda: pm.regroup_plan is None, timeout=40)
    assert abs(stopped_at[gids[1]] - stopped_at[gids[0]]) >= 2  # 3 s +-30 %
    client.post("/api/workers/stop", json={"all": True}, headers=auth)
