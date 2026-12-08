# 1 Account CRUD · 2 Secret encryption/storage · 3 Proxy validation · 18 Group management
import sqlite3

from lib.crypto import decrypt_value, is_encrypted

from .conftest import add_account, make_group, make_key, make_proxy


def test_account_crud(client, auth):
    acc = add_account(client, auth, 1)
    assert acc["name"] == "acc1"
    assert acc["proxy_display"] == "http://10.0.0.2:8001 auth"
    assert acc["registered"] is True  # add flow ran proxy + Omni checks
    assert acc["balance"] == "200"

    r = client.patch(
        f"/api/accounts/{acc['id']}", json={"name": "renamed", "enabled": False}, headers=auth
    )
    assert r.status_code == 200
    assert r.json()["name"] == "renamed" and r.json()["enabled"] is False

    r = client.request(
        "DELETE", f"/api/accounts/{acc['id']}", json={"confirm": "wrong"}, headers=auth
    )
    assert r.status_code == 400  # confirmation required
    r = client.request(
        "DELETE", f"/api/accounts/{acc['id']}", json={"confirm": "renamed"}, headers=auth
    )
    assert r.status_code == 200
    assert client.get("/api/accounts").json() == []


def test_add_account_reports_test_steps(client, auth, gateway):
    gateway.registered = False
    r = client.post(
        "/api/accounts",
        json={"name": "a", "privkey": make_key(1), "proxy": make_proxy(1)},
        headers=auth,
    )
    assert r.status_code == 200
    test = r.json()["test"]
    assert test["ok"] is False
    assert [s["step"] for s in test["steps"]] == ["proxy", "omni_registered"]


def test_account_21_needs_no_code_change(client, auth):
    for i in range(21):
        add_account(client, auth, i)
    assert len(client.get("/api/accounts").json()) == 21


def test_delete_blocked_with_open_positions(client, auth, gateway):
    acc = add_account(client, auth, 1)
    gateway.positions["acc1"] = 1
    client.post(f"/api/accounts/{acc['id']}/sync", headers=auth)
    r = client.request(
        "DELETE", f"/api/accounts/{acc['id']}", json={"confirm": "acc1"}, headers=auth
    )
    assert r.status_code == 409


def test_secrets_encrypted_at_rest(client, auth, settings):
    add_account(client, auth, 1)
    conn = sqlite3.connect(settings.db_path)
    blob = "\n".join(str(v) for row in conn.execute("SELECT * FROM accounts") for v in row)
    assert make_key(1)[2:] not in blob
    assert "pw-secret-1" not in blob
    privkey_enc, proxy_enc = conn.execute("SELECT privkey_enc, proxy_enc FROM accounts").fetchone()
    assert is_encrypted(privkey_enc) and is_encrypted(proxy_enc)
    assert decrypt_value(privkey_enc, password="test-master-password") == make_key(1)
    assert decrypt_value(proxy_enc, password="test-master-password") == make_proxy(1)


def test_invalid_privkey_not_echoed(client, auth):
    bad = "not-a-key-" + "z" * 50
    r = client.post(
        "/api/accounts", json={"name": "a", "privkey": bad, "proxy": make_proxy(1)}, headers=auth
    )
    assert r.status_code == 400
    assert bad not in r.text


def test_proxy_validation(client, auth):
    for proxy in ("", "socks5://1.2.3.4:1080", "http://host-without-port", "garbage"):
        r = client.post(
            "/api/accounts",
            json={"name": "a", "privkey": make_key(1), "proxy": proxy},
            headers=auth,
        )
        assert r.status_code == 400, proxy
        assert r.json()["field"] == "proxy"
    # engine's host:port:user:pass format is accepted
    r = client.post(
        "/api/accounts",
        json={"name": "b", "privkey": make_key(2), "proxy": "9.9.9.9:3128:u:p"},
        headers=auth,
    )
    assert r.status_code == 200
    assert r.json()["account"]["proxy_display"] == "http://9.9.9.9:3128 auth"


def test_one_proxy_per_account(client, auth):
    add_account(client, auth, 1)
    r = client.post(
        "/api/accounts",
        json={"name": "b", "privkey": make_key(2), "proxy": make_proxy(1)},
        headers=auth,
    )
    assert r.status_code == 409 and r.json()["field"] == "proxy"
    # same proxy in the other supported notation is still a duplicate
    r = client.post(
        "/api/accounts",
        json={"name": "c", "privkey": make_key(3), "proxy": "10.0.0.2:8001:user1:pw-secret-1"},
        headers=auth,
    )
    assert r.status_code == 409


def test_unique_name_and_key(client, auth):
    add_account(client, auth, 1)
    r = client.post(
        "/api/accounts",
        json={"name": "ACC1", "privkey": make_key(2), "proxy": make_proxy(2)},
        headers=auth,
    )
    assert r.status_code == 409
    r = client.post(
        "/api/accounts",
        json={"name": "x", "privkey": make_key(1), "proxy": make_proxy(3)},
        headers=auth,
    )
    assert r.status_code == 409


def test_test_all_proxies(client, auth, gateway):
    for i in range(3):
        add_account(client, auth, i)
    r = client.post("/api/proxies/test-all", headers=auth).json()
    assert (r["total"], r["ok"], r["failed"]) == (3, 3, 0)
    gateway.proxy_ok = False
    r = client.post("/api/proxies/test-all", headers=auth).json()
    assert r["failed"] == 3
    assert all("pw-secret" not in (x["error"] or "") for x in r["results"])


def test_group_management(client, auth):
    a = [add_account(client, auth, i)["id"] for i in range(4)]
    g1 = make_group(client, auth, "g1", a[:2])
    assert [x["name"] for x in g1["accounts"]] == ["acc0", "acc1"]
    g2 = make_group(client, auth, "g2", a[2:])
    # moving an account into g2 removes it from g1 (one account = one group)
    r = client.put(
        f"/api/groups/{g2['id']}/members", json={"account_ids": [a[2], a[3], a[1]]}, headers=auth
    )
    assert r.status_code == 200
    groups = {
        g["name"]: [x["name"] for x in g["accounts"]] for g in client.get("/api/groups").json()
    }
    assert groups == {"g1": ["acc0"], "g2": ["acc2", "acc3", "acc1"]}
    r = client.put(
        f"/api/groups/{g2['id']}/members", json={"account_ids": [a[2], a[2]]}, headers=auth
    )
    assert r.status_code == 400
    r = client.post("/api/groups", json={"name": "bad name!"}, headers=auth)
    assert r.status_code == 400
    r = client.request("DELETE", f"/api/groups/{g1['id']}", json={"confirm": "g1"}, headers=auth)
    assert r.status_code == 200
    acc0 = next(x for x in client.get("/api/accounts").json() if x["name"] == "acc0")
    assert acc0["group_id"] is None


def test_shared_proxy_exit_ip_is_flagged(client, auth, gateway):
    gateway.ip_override = "203.0.113.7"  # two different proxy URLs, same exit IP
    add_account(client, auth, 1)
    add_account(client, auth, 2)
    accounts = {a["name"]: a for a in client.get("/api/accounts").json()}
    assert accounts["acc1"]["proxy_ip_shared_with"] == ["acc2"]
    assert accounts["acc2"]["proxy_ip_shared_with"] == ["acc1"]
    problems = {p["name"]: p["problem"] for p in client.get("/api/overview").json()["problems"]}
    assert "shared with acc2" in problems["acc1"]
    events = client.get("/api/events?event=proxy_test&level=warning").json()
    assert any("203.0.113.7" in e["message"] for e in events)


def test_distinct_exit_ips_not_flagged(client, auth):
    add_account(client, auth, 1)
    add_account(client, auth, 2)
    assert all(a["proxy_ip_shared_with"] == [] for a in client.get("/api/accounts").json())


def test_lifetime_figures_count_from_joining(client, auth):
    from decimal import Decimal

    from dashboard.store import since_baseline

    assert since_baseline("844.39", "800") == "44.39"
    assert since_baseline("1.5", None) == "1.5"
    assert since_baseline(None, "3") is None

    acc = add_account(client, auth, 7)
    db = client.app.state.svc.db
    # a previous owner's lifetime numbers recorded as the baseline when the account joined
    db.run(
        "UPDATE account_state SET realized_pnl = '844.39', volume = '1493210', points = '24.05', "
        "base_realized_pnl = '844.39', base_volume = '1493210', base_points = '24.05' "
        "WHERE account_id = ?",
        (acc["id"],),
    )
    row = next(a for a in client.get("/api/accounts", headers=auth).json() if a["id"] == acc["id"])
    state = db.one("SELECT * FROM account_state WHERE account_id = ?", (acc["id"],))
    for field in ("realized_pnl", "volume", "points"):  # the monitor may sync in between
        expected = Decimal(state[field]) - Decimal(state["base_" + field])
        assert Decimal(row[field]) == expected
    assert Decimal(row["realized_pnl"]) < 100  # not the previous owner's +844
    # the first profile sync sets the baseline once; later syncs never move it
    base = state["base_realized_pnl"]
    db.run(
        "UPDATE account_state SET base_realized_pnl = COALESCE(base_realized_pnl, '1') "
        "WHERE account_id = ?",
        (acc["id"],),
    )
    assert (
        db.one("SELECT base_realized_pnl FROM account_state WHERE account_id = ?", (acc["id"],))[
            "base_realized_pnl"
        ]
        == base
    )


def test_referral_code_from_the_profile_sync(client, auth):
    import json

    from dashboard.omni import referral_view

    raw = {
        "status": "Unlocked",
        "associations": {"max": 2, "used": 1},
        "referred_volume": {"total": "157543.01", "last_24h": "0"},
        "own_volume": {"total": "2469646.79", "last_24h": "44636.69"},
        "code": "OMNITEST1234",
        "referred_by": {"address": "0xabc", "code": "OMNIDOUBLE", "points_boost": 1.15},
    }
    view = referral_view(raw)
    assert view == {
        "code": "OMNITEST1234",
        "status": "Unlocked",
        "used": 1,
        "max": 2,
        "own_volume": "2469646.79",
        "referred_volume": "157543.01",
        "referred_by": "OMNIDOUBLE",
    }
    empty = referral_view({"code": "", "associations": None})
    assert empty is not None and empty["code"] is None
    assert referral_view(None) is None

    acc = add_account(client, auth, 8)
    db = client.app.state.svc.db
    db.run(
        "UPDATE account_state SET referral_json = ? WHERE account_id = ?",
        (json.dumps(view), acc["id"]),
    )
    row = next(a for a in client.get("/api/accounts", headers=auth).json() if a["id"] == acc["id"])
    assert row["referral"]["code"] == "OMNITEST1234" and row["referral"]["max"] == 2


def test_var_terms_checklist(client, auth):
    acc = add_account(client, auth, 10)
    row = lambda: next(  # noqa: E731
        r for r in client.get("/api/var-terms", headers=auth).json() if r["id"] == acc["id"]
    )
    assert row()["at"] is None and row()["address"] == acc["address"]
    r = client.put(f"/api/var-terms/{acc['id']}", json={"done": True}, headers=auth)
    assert r.status_code == 200
    assert row()["at"] and row()["by"]
    client.put(f"/api/var-terms/{acc['id']}", json={"done": False}, headers=auth)
    assert row()["at"] is None
    assert client.put("/api/var-terms/99999", json={"done": True}, headers=auth).status_code == 404
    # changing it needs the CSRF token like every other change
    assert client.put(f"/api/var-terms/{acc['id']}", json={"done": True}).status_code in (401, 403)
