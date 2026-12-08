# Regroup button: even sizes, by balance or seeded random, only when everything is stopped and flat.

import pytest

from dashboard.regroup import even_sizes
from dashboard.store import StoreError

from .conftest import add_account, make_group
from .test_workers import group_status, wait_for


@pytest.mark.parametrize(
    ("n", "k", "sizes"),
    [
        (27, 5, [5, 5, 5, 4, 4, 4]),
        (25, 5, [5] * 5),
        (6, 5, [3, 3]),
        (7, 3, [3, 2, 2]),
        (2, 5, [2]),
        (9, 2, [2, 2, 2, 2, 1]),
    ],
)
def test_even_sizes(n, k, sizes):
    if min(sizes) < 2:
        with pytest.raises(StoreError):
            even_sizes(n, k)
    else:
        assert even_sizes(n, k) == sizes


def seed_accounts(client, auth, gateway, n=7):
    ids = [add_account(client, auth, i)["id"] for i in range(n)]
    svc = client.app.state.svc
    for i, acc_id in enumerate(ids):  # distinct balances: acc0 richest
        svc.db.run(
            "UPDATE account_state SET balance = ? WHERE account_id = ?", (str(300 - i * 10), acc_id)
        )
    return ids


def preview(client, **body):
    r = client.post("/api/groups/regroup/preview", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_preview_by_balance(client, auth, gateway):
    seed_accounts(client, auth, gateway)
    p = preview(client, max_size=3, method="balance")
    assert [len(g["accounts"]) for g in p["groups"]] == [3, 2, 2]
    assert [a["name"] for a in p["groups"][0]["accounts"]] == [
        "acc6",
        "acc5",
        "acc4",
    ]  # poorest first
    assert p["groups"][0]["min_balance"] == 240.0
    assert p["blockers"] == [] and p["profile"] == "Робочий"


def test_random_preview_matches_apply(client, auth, gateway):
    seed_accounts(client, auth, gateway)
    p = preview(client, max_size=3, method="random", seed=42)
    again = preview(client, max_size=3, method="random", seed=42)
    assert p["groups"] == again["groups"]
    r = client.post(
        "/api/groups/regroup",
        json={"max_size": 3, "method": "random", "seed": p["seed"], "confirm": True},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    groups = {
        g["name"]: [a["name"] for a in g["accounts"]] for g in client.get("/api/groups").json()
    }
    assert groups == {g["name"]: [a["name"] for a in g["accounts"]] for g in p["groups"]}


def test_apply_replaces_groups_and_sets_profile(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=4)
    make_group(client, auth, "old", ids[:2])
    client.patch(f"/api/accounts/{ids[3]}", json={"enabled": False}, headers=auth)
    v = client.get("/api/strategy").json()["version"]
    client.post(
        "/api/strategy/apply",
        json={
            "profiles": {**v["profiles"], "Тест": v["profiles"]["Робочий"]},
            "default": "Робочий",
            "groups": {},
            "base_version": v["id"],
            "confirm": True,
        },
        headers=auth,
    )
    p = preview(client, max_size=5, method="balance", profile="Тест")
    assert p["replaces"] == ["old"] and p["disabled"] == ["acc3"] and p["accounts"] == 3
    r = client.post(
        "/api/groups/regroup",
        json={
            "max_size": 5,
            "method": "balance",
            "seed": p["seed"],
            "profile": "Тест",
            "confirm": True,
        },
        headers=auth,
    )
    assert r.status_code == 200, r.text
    groups = client.get("/api/groups").json()
    assert [(g["name"], g["profile"], [a["name"] for a in g["accounts"]]) for g in groups] == [
        ("g01", "Тест", ["acc2", "acc1", "acc0"])
    ]
    acc3 = next(a for a in client.get("/api/accounts").json() if a["name"] == "acc3")
    assert acc3["group_id"] is None


def test_blocked_while_running_or_with_positions(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=4)
    gid = make_group(client, auth, "live", ids[:2])["id"]
    client.post("/api/workers/start", json={"group_ids": [gid], "confirm": True}, headers=auth)
    wait_for(lambda: group_status(client, gid)["status"] == "running")
    p = preview(client, max_size=2, method="balance")
    assert any("live" in b for b in p["blockers"])
    r = client.post(
        "/api/groups/regroup",
        json={"max_size": 2, "seed": p["seed"], "confirm": True},
        headers=auth,
    )
    assert r.status_code == 409
    assert group_status(client, gid)["status"] == "running"  # untouched
    client.post("/api/workers/stop", json={"all": True}, headers=auth)

    gateway.positions["acc0"] = 1
    client.post(f"/api/accounts/{ids[0]}/sync", headers=auth)
    p = preview(client, max_size=2, method="balance")
    assert any("acc0" in b for b in p["blockers"])
    r = client.post(
        "/api/groups/regroup",
        json={"max_size": 2, "seed": p["seed"], "confirm": True},
        headers=auth,
    )
    assert r.status_code == 409


def test_regroup_requires_confirmation(client, auth, gateway):
    seed_accounts(client, auth, gateway, n=2)
    r = client.post("/api/groups/regroup", json={"max_size": 2, "seed": 1}, headers=auth)
    assert r.status_code == 400
    assert client.get("/api/groups").json() == []


def test_regroup_only_chosen_groups_keeps_the_others(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=8)
    g1 = make_group(client, auth, "g01", ids[0:2])["id"]
    make_group(client, auth, "g02", ids[2:4])
    g3 = make_group(client, auth, "g03", ids[4:6])["id"]
    make_group(client, auth, "g04", ids[6:8])
    # g02 is trading: it must not block a regroup of g01 + g03
    client.post(
        "/api/workers/start",
        json={"group_ids": [make_group_id(client, "g02")], "confirm": True},
        headers=auth,
    )
    p = preview(client, max_size=4, method="random", group_ids=[g1, g3])
    assert p["blockers"] == [] and p["accounts"] == 4 and p["replaces"] == ["g01", "g03"]
    assert [g["name"] for g in p["groups"]] == ["g01"]  # 4 accounts, max 4: one group, own name
    r = client.post(
        "/api/groups/regroup",
        json={
            "max_size": 4,
            "method": "random",
            "seed": p["seed"],
            "group_ids": [g1, g3],
            "confirm": True,
        },
        headers=auth,
    )
    assert r.status_code == 200, r.text
    groups = {
        g["name"]: sorted(a["name"] for a in g["accounts"])
        for g in client.get("/api/groups").json()
    }
    assert groups["g02"] == ["acc2", "acc3"] and groups["g04"] == ["acc6", "acc7"]  # untouched
    assert groups["g01"] == ["acc0", "acc1", "acc4", "acc5"] and "g03" not in groups
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_regroup_chosen_group_that_is_running_is_blocked(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=4)
    g1 = make_group(client, auth, "g01", ids[0:2])["id"]
    g2 = make_group(client, auth, "g02", ids[2:4])["id"]
    client.post("/api/workers/start", json={"group_ids": [g1], "confirm": True}, headers=auth)
    p = preview(client, max_size=2, method="balance", group_ids=[g1, g2])
    assert any("g01" in b for b in p["blockers"])
    # more groups than the chosen names: new names never collide with groups that stay
    p = preview(client, max_size=2, method="balance", group_ids=[g2])
    assert [g["name"] for g in p["groups"]] == ["g02"]
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def make_group_id(client, name):
    return next(g["id"] for g in client.get("/api/groups").json() if g["name"] == name)


def test_strategy_test_groups_stay_out_of_regroup_all(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=6)
    make_group(client, auth, "g01", ids[0:2])
    make_group(client, auth, "g02", ids[2:4])
    t = make_group(client, auth, "g03", ids[4:6])["id"]
    r = client.post("/api/groups/section", json={"group_ids": [t], "section": "test"}, headers=auth)
    assert r.status_code == 200 and r.json()["moved"] == ["g03"]
    # the test group may even be trading: regrouping the main groups does not care
    client.post("/api/workers/start", json={"group_ids": [t], "confirm": True}, headers=auth)
    p = preview(client, max_size=2, method="balance")
    assert p["blockers"] == [] and p["accounts"] == 4
    assert p["replaces"] == ["g01", "g02"] and p["keeps"] == ["g03"]
    assert [g["name"] for g in p["groups"]] == ["g01", "g02"]  # never "g03"
    r = client.post(
        "/api/groups/regroup",
        json={"max_size": 2, "method": "balance", "seed": p["seed"], "confirm": True},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    groups = {
        g["name"]: (g["section"], sorted(a["name"] for a in g["accounts"]))
        for g in client.get("/api/groups").json()
    }
    assert groups["g03"] == ("test", ["acc4", "acc5"])
    assert {k: v[0] for k, v in groups.items()} == {"g01": "main", "g02": "main", "g03": "test"}
    client.post("/api/groups/section", json={"group_ids": [t], "section": "main"}, headers=auth)
    assert (
        next(g for g in client.get("/api/groups").json() if g["name"] == "g03")["section"] == "main"
    )
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_more_new_groups_than_test_free_names(client, auth, gateway):
    ids = seed_accounts(client, auth, gateway, n=6)
    make_group(client, auth, "g01", ids[0:4])
    t = make_group(client, auth, "g02", ids[4:6])["id"]
    client.post("/api/groups/section", json={"group_ids": [t], "section": "test"}, headers=auth)
    p = preview(client, max_size=2, method="balance")
    assert [g["name"] for g in p["groups"]] == ["g01", "g03"]  # g02 belongs to the tests
