# Workers outlive a dashboard restart: they write their own log file, the next dashboard run
# adopts them (pid file + /proc cmdline) and STOP / "update after the cycle" keep working.
import os
import signal
import time

import pytest
from fastapi.testclient import TestClient

from dashboard.app import create_app
from dashboard.process_manager import _pid_alive

from .conftest import ADMIN_PASSWORD
from .test_workers import group_status, setup_groups, start, wait_for

posix_only = pytest.mark.skipif(os.name != "posix", reason="adoption reads /proc, POSIX only")


def login(c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    return {"x-csrf-token": r.json()["csrf"]}


def events(c):
    return [e["message"] for e in c.get("/api/events?limit=500").json()]


@pytest.fixture
def keep(settings, gateway):
    settings.keep_workers = True
    pids = []
    yield settings, pids
    for pid in pids:  # never leave a fake worker behind
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except ProcessLookupError:
            pass


def boot(settings, gateway, first=False):
    app = create_app(settings, gateway=gateway)
    if first:
        app.state.svc.auth.create_user("admin", ADMIN_PASSWORD)
    return TestClient(app)


@posix_only
def test_worker_keeps_running_and_is_adopted(keep, gateway):
    settings, pids = keep
    with boot(settings, gateway, first=True) as c:
        auth = login(c)
        gid = setup_groups(c, auth)[0]
        assert start(c, auth, [gid]).status_code == 200
        wait_for(lambda: group_status(c, gid)["status"] == "running")
        pid = group_status(c, gid)["pid"]
        pids.append(pid)
        c.app.state.svc.pm.drain_min_age = 1.0
    # the dashboard is gone: the worker is not
    time.sleep(1)
    assert _pid_alive(pid)

    with boot(settings, gateway) as c:
        auth = login(c)
        st = group_status(c, gid)
        assert st["status"] == "running" and st["pid"] == pid
        assert any("adopted after the dashboard restart" in m for m in events(c))
        pm = c.app.state.svc.pm
        pm.drain_min_age = 0.0
        pm._cooldown_sec = lambda g: 0.5
        # the new dashboard follows the worker's log file and can drain it
        c.post("/api/workers/update", json={"all": True, "mode": "restart"}, headers=auth)
        wait_for(lambda: any("Update requested" in m for m in events(c)), timeout=15)
        wait_for(
            lambda: (
                group_status(c, gid)["status"] == "running" and group_status(c, gid)["pid"] != pid
            ),
            timeout=30,
        )
        new_pid = group_status(c, gid)["pid"]
        pids.append(new_pid)
        assert not _pid_alive(pid)
        # STOP still reaches it (graceful SIGINT path of the engine); let the fresh fake worker
        # get into its loop first (a SIGINT during its imports skips the cleanup lines)
        time.sleep(1.5)
        c.post("/api/workers/stop", json={"group_ids": [gid]}, headers=auth)
        wait_for(lambda: group_status(c, gid)["status"] == "stopped", timeout=15)
        assert any("Shutdown cleanup complete" in m for m in events(c))
        assert not _pid_alive(new_pid)


@posix_only
def test_adopted_worker_stop_and_crash_detection(keep, gateway):
    settings, pids = keep
    with boot(settings, gateway, first=True) as c:
        auth = login(c)
        gid = setup_groups(c, auth)[0]
        start(c, auth, [gid])
        wait_for(lambda: group_status(c, gid)["status"] == "running")
        pid = group_status(c, gid)["pid"]
        pids.append(pid)
    with boot(settings, gateway) as c:
        auth = login(c)
        assert group_status(c, gid)["pid"] == pid
        os.kill(
            pid, getattr(signal, "SIGKILL", signal.SIGTERM)
        )  # dies while adopted: exit code unknown -> crash
        wait_for(lambda: group_status(c, gid)["status"] in ("backoff", "running", "error"), 15)
        wait_for(lambda: any("exited unexpectedly" in m for m in events(c)), timeout=15)
        c.post("/api/workers/stop", json={"all": True}, headers=auth)
        wait_for(lambda: group_status(c, gid)["status"] == "stopped", timeout=15)
        st = group_status(c, gid)
        if st.get("pid"):
            pids.append(st["pid"])


@posix_only
def test_pipe_fed_worker_of_an_old_run_is_not_adopted(keep, gateway):
    settings, pids = keep
    with boot(settings, gateway, first=True) as c:
        auth = login(c)
        gid = setup_groups(c, auth)[0]
        start(c, auth, [gid])
        wait_for(lambda: group_status(c, gid)["status"] == "running")
        pid = group_status(c, gid)["pid"]
        pids.append(pid)
        pid_file = c.app.state.svc.pm.pid_dir / f"{gid}.pid"
    pid_file.write_text(str(pid))  # the old format: output went into a pipe
    with boot(settings, gateway) as c:
        login(c)
        assert group_status(c, gid)["status"] == "orphaned"


@posix_only
def test_update_waits_for_money_jobs(client, auth):
    setup_groups(client, auth)  # stopped: nothing to drain, only the money job to wait for
    pm = client.app.state.svc.pm
    busy = {"what": "депозити"}
    pm.money_busy = lambda: busy["what"]
    pm.money_recheck_sec = 0.2
    exits = []
    pm.request_shutdown = lambda: exits.append(1)
    r = client.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
    assert r.status_code == 200, r.text
    time.sleep(1)
    assert pm.exit_code == 0 and not exits  # waits while the deposits run
    r = client.post(
        "/api/deposits",
        json={"account_ids": [1], "value": "10", "confirm": "DEPOSIT"},
        headers=auth,
    )
    assert r.status_code == 409  # no new money job while an update waits
    busy["what"] = None
    wait_for(lambda: pm.exit_code == 75, timeout=5)


@posix_only
def test_start_queue_continues_after_restart(keep, gateway):
    settings, pids = keep
    with boot(settings, gateway, first=True) as c:
        auth = login(c)
        gids = setup_groups(c, auth, n_groups=3)
        r = c.post(
            "/api/workers/start",
            json={"group_ids": gids, "confirm": True, "interval_sec": 60},
            headers=auth,
        )
        assert r.status_code == 200, r.text
        wait_for(lambda: group_status(c, gids[0])["status"] == "running")
        pids.append(group_status(c, gids[0])["pid"])
        planned = {g: group_status(c, g)["queued_at"] for g in gids[1:]}
        assert all(planned.values())  # still waiting in the queue
    with boot(settings, gateway) as c:
        auth = login(c)
        assert any("Start queue continues after the restart" in m for m in events(c))
        assert not any("Start queue cancelled" in m for m in events(c))
        pm = c.app.state.svc.pm
        assert pm._queue_task is not None and not pm._queue_task.done()
        # same planned times as before the restart (the queue was not restarted from zero)
        for g, t in planned.items():
            assert abs(group_status(c, g)["queued_at"] - t) < 1
        c.post("/api/workers/queue/cancel", headers=auth)
        c.post("/api/workers/stop", json={"all": True}, headers=auth)
        wait_for(lambda: group_status(c, gids[0])["status"] == "stopped", timeout=15)


@posix_only
def test_update_in_progress_continues_after_restart(keep, gateway):
    settings, pids = keep
    with boot(settings, gateway, first=True) as c:
        auth = login(c)
        gids = setup_groups(c, auth, n_groups=2)
        start(c, auth, gids[:1])
        wait_for(lambda: group_status(c, gids[0])["status"] == "running")
        pid = group_status(c, gids[0])["pid"]
        pids.append(pid)
        c.app.state.svc.pm.drain_min_age = 3600.0  # the signal is still pending at the restart
        r = c.post("/api/workers/update", json={"all": True, "mode": "update"}, headers=auth)
        assert r.status_code == 200, r.text
    with boot(settings, gateway) as c:
        auth = login(c)
        pm = c.app.state.svc.pm
        assert any("Update after the cycle continues" in m for m in events(c))
        assert gids[0] in pm.draining and pm.update_plan["groups"] == [gids[0]]
        exits = []
        pm.request_shutdown = lambda: exits.append(1)
        # START stays blocked while the update waits
        assert "оновлення" in start(c, auth, gids[1:]).text
        assert group_status(c, gids[1])["status"] == "stopped"
        time.sleep(1.5)
        pm._signal_drain(gids[0], pm._procs[gids[0]])
        wait_for(lambda: pm.exit_code == 75, timeout=15)
        assert pm.db.get_setting("resume_after_update")["groups"] == [gids[0]]
        assert not _pid_alive(pid)
