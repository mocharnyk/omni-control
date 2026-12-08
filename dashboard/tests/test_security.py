# 4 Authentication · 16 No secret leakage · 17 API authorization
import json

import pytest

from dashboard.vault import redact

from .conftest import ADMIN_PASSWORD, add_account, make_group, make_key, make_proxy

MUTATING = [
    ("post", "/api/accounts"),
    ("patch", "/api/accounts/1"),
    ("delete", "/api/accounts/1"),
    ("post", "/api/accounts/1/test"),
    ("post", "/api/accounts/1/sync"),
    ("post", "/api/proxies/test-all"),
    ("post", "/api/groups"),
    ("patch", "/api/groups/1"),
    ("put", "/api/groups/1/members"),
    ("delete", "/api/groups/1"),
    ("post", "/api/workers/start"),
    ("post", "/api/workers/stop"),
    ("post", "/api/workers/restart"),
    ("post", "/api/close"),
    ("post", "/api/strategy/apply"),
    ("put", "/api/settings/captcha-key"),
    ("post", "/api/competition/join"),
    ("post", "/api/auth/password"),
    ("post", "/api/auth/logout"),
    ("post", "/api/stats/refresh"),
    ("post", "/api/deposits/preview"),
    ("post", "/api/deposits"),
    ("post", "/api/accounts/import/check"),
    ("post", "/api/accounts/import"),
    ("post", "/api/groups/regroup"),
    ("put", "/api/settings/telegram"),
    ("post", "/api/settings/telegram/test"),
    ("post", "/api/workers/queue/cancel"),
    ("post", "/api/workers/stop-queue/cancel"),
]

READ = [
    "/api/overview",
    "/api/accounts",
    "/api/groups",
    "/api/positions",
    "/api/strategy",
    "/api/strategy/versions",
    "/api/events",
    "/api/settings",
    "/api/system",
    "/api/competition",
    "/api/stats",
]


def test_login_logout(client):
    assert client.get("/api/accounts").status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    csrf = r.json()["csrf"]
    assert client.get("/api/accounts").status_code == 200
    assert client.post("/api/auth/logout", headers={"x-csrf-token": csrf}).status_code == 200
    assert client.get("/api/accounts").status_code == 401


def test_login_rate_limit(client):
    for _ in range(5):
        client.post("/api/auth/login", json={"username": "admin", "password": "nope-nope-nope"})
    r = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 429


def test_session_cookie_secure_flag_in_production(settings, gateway):
    from fastapi.testclient import TestClient

    from dashboard.app import create_app

    settings.cookie_secure = True
    app = create_app(settings, gateway=gateway)
    app.state.svc.auth.create_user("admin", ADMIN_PASSWORD)
    with TestClient(app, base_url="https://testserver") as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
        assert "secure" in r.headers["set-cookie"].lower()


def test_short_password_rejected(client):
    from dashboard.auth import AuthError, hash_password

    with pytest.raises(AuthError):
        hash_password("short")


@pytest.mark.parametrize(("method", "path"), MUTATING)
def test_mutations_require_session(client, method, path):
    r = client.request(method.upper(), path, json={})
    assert r.status_code == 401


@pytest.mark.parametrize(("method", "path"), MUTATING)
def test_mutations_require_csrf(client, auth, method, path):
    r = client.request(method.upper(), path, json={})
    assert r.status_code == 403
    r = client.request(method.upper(), path, json={}, headers={"x-csrf-token": "forged"})
    assert r.status_code == 403


@pytest.mark.parametrize("path", READ)
def test_reads_require_session(client, path):
    assert client.get(path).status_code == 401


def test_health_is_public_but_minimal(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and set(r.json()) == {"status"}


def test_no_secret_leakage_anywhere(client, auth, gateway, monkeypatch):
    accs = [add_account(client, auth, i)["id"] for i in range(2)]
    gid = make_group(client, auth, "g", accs)["id"]
    client.put("/api/settings/captcha-key", json={"value": "astrum-secret-key-123"}, headers=auth)
    gateway.fail_snapshot.add("acc0")  # error message contains key + proxy
    client.post(f"/api/accounts/{accs[0]}/sync", headers=auth)
    client.post("/api/workers/preview", json={"group_ids": [gid]})
    monkeypatch.setenv("FAKE_WORKER_MODE", "leak")
    client.post("/api/workers/start", json={"group_ids": [gid], "confirm": True}, headers=auth)

    secrets = [
        make_key(0),
        make_key(0)[2:],
        make_key(1)[2:],
        "pw-secret-0",
        "pw-secret-1",
        make_proxy(0),
        "astrum-secret-key-123",
        "test-master-password",
        "enc:",
        "secretpw",
    ]
    import time

    time.sleep(1.0)
    bodies = [client.get(p).text for p in READ if p != "/api/competition"]
    bodies.append(client.get(f"/api/workers/{gid}/log").text)
    bodies.append(client.post("/api/workers/preview", json={"group_ids": [gid]}).text)
    bodies.append(client.post("/api/close/preview", json={"all": True}).text)
    for body in bodies:
        for s in secrets:
            assert s not in body, (s, body[:300])
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_privkey_never_returned_after_save(client, auth):
    r = client.post(
        "/api/accounts",
        json={"name": "a", "privkey": make_key(5), "proxy": make_proxy(5)},
        headers=auth,
    )
    body = json.dumps(r.json())
    assert make_key(5)[2:] not in body and "privkey" not in r.json()["account"]


@pytest.mark.parametrize(
    "text",
    [
        "key 0x" + "ab" * 32 + " end",
        "raw " + "cd" * 32,
        "enc:Z0FBQUFBQm5fake_blob==",
        "proxy http://bob:hunter2@1.2.3.4:8080 failed",
        "proxy 1.2.3.4:8080:bob:hunter2 failed",
        'cookie vr-token="abc.def.ghi"',
        '{"clientKey": "astrum-123"}',
    ],
)
def test_redaction_patterns(text):
    out = redact(text)
    for s in ("ab" * 32, "cd" * 32, "Z0FBQUFBQm5fake_blob", "hunter2", "abc.def.ghi", "astrum-123"):
        assert s not in out
