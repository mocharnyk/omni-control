import os
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import lib.crypto as crypto

os.environ["DF_CONFIG_PASSWORD"] = "test-master-password"
os.environ.pop("CAPTCHA_KEY", None)

from dashboard.app import create_app  # noqa: E402
from dashboard.omni import (  # noqa: E402
    AccountCheck,
    AccountSecrets,
    OpenState,
    PositionView,
    Profile,
    ProxyResult,
    Snapshot,
)
from dashboard.settings import Settings  # noqa: E402

FAKE_WORKER = Path(__file__).with_name("fake_worker.py")
ADMIN_PASSWORD = "correct-horse-battery"


def make_key(i: int) -> str:
    return "0x" + f"{i + 1:02x}" * 32


def make_proxy(i: int) -> str:
    return f"http://user{i}:pw-secret-{i}@10.0.0.{i + 1}:8{i:03d}"


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch):
    """PBKDF2 at 480k iterations is slow; keep the same code path with fewer iterations."""
    orig = crypto._derive_key
    monkeypatch.setattr(
        crypto, "_derive_key", lambda pwd, salt, iters=480000: orig(pwd, salt, 1000)
    )


class FakeGateway:
    """Omni stand-in at the gateway boundary (no wire protocol is frozen here)."""

    def __init__(self) -> None:
        self.positions: dict[str, int] = {}
        self.balance = Decimal("200")
        self.registered = True
        self.proxy_ok = True
        self.close_calls: list[str] = []
        self.sticky: set[str] = set()  # accounts whose positions never close
        self.fail_snapshot: set[str] = set()
        self.ip_override: str | None = None
        self.history_data: dict[str, dict] = {}
        self.wallets: dict[str, Decimal] = {}
        self.deposits: list[tuple[str, Decimal]] = []
        self.deposit_fail: set[str] = set()
        self.deposit_delay = 0.0

    async def test_proxy(self, proxy):
        if not proxy:
            return ProxyResult("missing")
        ip = self.ip_override or f"198.51.100.{sum(map(ord, proxy)) % 250 + 1}"
        return (
            ProxyResult("ok", ip, 42)
            if self.proxy_ok
            else ProxyResult("failed", error=f"connect failed via {proxy}")
        )

    async def check_account(self, acc: AccountSecrets):
        return AccountCheck(self.registered, self.balance if self.registered else None)

    async def snapshot(self, acc: AccountSecrets):
        if acc.name in self.fail_snapshot:
            raise RuntimeError(f"boom with key {acc.privkey} via {acc.proxy}")
        views = [
            PositionView(
                "XAUS",
                "long",
                Decimal("0.01"),
                Decimal("2000"),
                Decimal("2010"),
                10,
                Decimal("0.1"),
            )
            for _ in range(self.positions.get(acc.name, 0))
        ]
        return Snapshot(self.balance, views)

    async def profile(self, acc):
        return Profile(Decimal("-1.5"), Decimal("1000"), Decimal("3"))

    async def close_all(self, acc):
        self.close_calls.append(acc.name)
        if acc.name not in self.sticky:
            self.positions[acc.name] = 0

    async def open_state(self, acc):
        return OpenState(self.positions.get(acc.name, 0), 0)

    async def competition_status(self, acc):
        return {"ongoing": False}

    async def history(self, acc, *, ttl):
        return self.history_data.get(acc.name, {"trades": [], "transfers": [], "points": []})

    async def deposit_balances(self, acc):
        from strategy.deposit import DepositBalances

        return DepositBalances(
            self.balance, self.wallets.get(acc.name, Decimal(0)), Decimal("0.001")
        )

    async def deposit(self, acc, amount):
        import asyncio

        await asyncio.sleep(self.deposit_delay)
        self.deposits.append((acc.name, amount))
        if acc.name in self.deposit_fail:
            raise RuntimeError(f"Omni transfer confirmation timed out (key {acc.privkey})")
        self.wallets[acc.name] -= amount
        return f"transfer-{acc.name}"

    async def competition_join(self, acc):
        return None

    def forget(self, account_id):
        pass

    async def aclose(self):
        pass


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings()
    s.data_dir = tmp_path / "data"
    s.runtime_dir = tmp_path / "runtime"
    s.static_dir = tmp_path / "static"
    s.cookie_secure = False
    s.monitor_enabled = False
    s.worker_command = [sys.executable, str(FAKE_WORKER)]
    s.stop_timeout_sec = 5
    s.keep_workers = False  # tests stop their fake workers on shutdown (adoption tests opt in)
    s.restart_backoff_sec = 1
    s.max_restarts = 2
    return s


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def client(settings, gateway):
    app = create_app(settings, gateway=gateway)
    app.state.svc.auth.create_user("admin", ADMIN_PASSWORD)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth(client) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    return {"x-csrf-token": r.json()["csrf"]}


def add_account(client, auth, i: int, **extra):
    body = {
        "name": f"acc{i}",
        "privkey": make_key(i),
        "proxy": make_proxy(i),
        "enabled": True,
        **extra,
    }
    r = client.post("/api/accounts", json=body, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["account"]


def make_group(client, auth, name: str, account_ids: list[int]):
    r = client.post("/api/groups", json={"name": name}, headers=auth)
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    r = client.put(f"/api/groups/{gid}/members", json={"account_ids": account_ids}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()
