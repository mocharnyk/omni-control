# Bulk import: same validation as Add Account, all-or-nothing, optional auto-grouping, background tests.
import sqlite3

from .conftest import add_account, make_key, make_proxy
from .test_workers import wait_for


def lines(*rows: str) -> str:
    return "\n".join(rows)


def check(client, auth, text, prefix="omni"):
    r = client.post(
        "/api/accounts/import/check", json={"text": text, "prefix": prefix}, headers=auth
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_check_formats_and_auto_names(client, auth):
    add_account(client, auth, 9, name="omni03")  # existing numbering continues after it
    text = lines(
        "# comment and blank lines are ignored",
        "",
        f"alpha, {make_key(1)}, {make_proxy(1)}",
        f"{make_key(2)}\t{make_proxy(2)}",
        f"{make_key(3)};10.0.0.9:8009:u:p",
    )
    r = check(client, auth, text)
    assert r["valid"] and r["count"] == 3
    assert [x["name"] for x in r["rows"]] == ["alpha", "omni04", "omni05"]
    assert [x["line"] for x in r["rows"]] == [3, 4, 5]
    assert r["rows"][2]["proxy_display"] == "http://10.0.0.9:8009 auth"
    assert make_key(1)[2:] not in str(r) and "pw-secret" not in str(r)


def test_check_reports_each_bad_line(client, auth):
    add_account(client, auth, 1)
    text = lines(
        f"a1, not-a-key, {make_proxy(5)}",
        f"a2, {make_key(6)}, garbage-proxy",
        f"a3, {make_key(1)}, {make_proxy(7)}",  # key already in dashboard
        f"a4, {make_key(8)}, {make_proxy(8)}",
        f"a5, {make_key(9)}, {make_proxy(8)}",  # proxy repeated within the batch
        "just-one-field",
    )
    r = check(client, auth, text)
    assert not r["valid"]
    errors = {x["line"]: x["error"] for x in r["rows"]}
    assert errors[1] and errors[2] and errors[3] and errors[5] and errors[6]
    assert errors[4] is None
    assert "not-a-key" not in str(r)


def test_import_is_all_or_nothing(client, auth, settings):
    text = lines(f"ok1, {make_key(1)}, {make_proxy(1)}", f"bad, xyz, {make_proxy(2)}")
    r = client.post("/api/accounts/import", json={"text": text}, headers=auth)
    assert r.status_code == 400 and "рядок 2" in r.json()["detail"]
    assert client.get("/api/accounts").json() == []


def test_import_creates_groups_and_tests_accounts(client, auth, settings):
    text = lines(*(f"{make_key(i)}, {make_proxy(i)}" for i in range(5)))
    r = client.post(
        "/api/accounts/import",
        json={"text": text, "prefix": "omni", "group_size": 2, "group_prefix": "g"},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["groups"] == ["g01", "g02", "g03"]
    done = wait_for(
        lambda: (j := client.get(f"/api/jobs/{job['id']}").json())["status"] != "running" and j,
        timeout=30,
    )
    assert done["ok"] == 5 and done["status"] == "done"

    accounts = client.get("/api/accounts").json()
    assert sorted(a["name"] for a in accounts) == ["omni01", "omni02", "omni03", "omni04", "omni05"]
    assert all(a["registered"] for a in accounts)
    groups = {
        g["name"]: [a["name"] for a in g["accounts"]] for g in client.get("/api/groups").json()
    }
    assert groups == {"g01": ["omni01", "omni02"], "g02": ["omni03", "omni04"], "g03": ["omni05"]}

    conn = sqlite3.connect(settings.db_path)
    blob = "\n".join(str(v) for row in conn.execute("SELECT * FROM accounts") for v in row)
    assert make_key(0)[2:] not in blob and "pw-secret" not in blob  # encrypted at rest


def test_import_limits(client, auth):
    r = client.post(
        "/api/accounts/import/check", json={"text": "   \n# only comments"}, headers=auth
    )
    assert r.status_code == 400
    text = lines(f"{make_key(1)}, {make_proxy(1)}")
    r = client.post("/api/accounts/import", json={"text": text, "group_size": 9}, headers=auth)
    assert r.status_code == 400
    assert client.get("/api/accounts").json() == []
