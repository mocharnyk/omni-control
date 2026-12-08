import hashlib
import hmac
from decimal import Decimal as D

import pytest

from dashboard.exchanges import ARB_USDC, BSC_USDC, ExchangeError, Gate

CHAINS = [
    {
        "chain": "ARBEVM",
        "contract_address": ARB_USDC,
        "is_withdraw_disabled": 0,
        "is_disabled": 0,
        "withdraw_amount_min": "0.01",
    },
    {
        "chain": "BSC",
        "contract_address": BSC_USDC,
        "is_withdraw_disabled": 0,
        "is_disabled": 0,
        "withdraw_amount_min": "0.01",
    },
]


def fake(gate, routes, calls):
    async def _call(method, path, params=None, body=None, signed=True):
        calls.append((method, path, params, body, signed))
        return routes[(method, path)]

    gate._call = _call


async def test_usdc_network_fee_and_withdraw():
    g, calls = Gate("k", "s"), []
    fake(
        g,
        {
            ("GET", "/wallet/currency_chains"): CHAINS,
            ("GET", "/wallet/withdraw_status"): [
                {"currency": "USDC", "withdraw_fix_on_chains": {"ARBEVM": "0.05", "BSC": "0"}}
            ],
            ("POST", "/withdrawals"): {"id": "w123"},
        },
        calls,
    )
    net = await g.usdc_network()
    assert (net.name, net.fee, net.minimum, net.withdraw_enabled) == (
        "ARBEVM",
        D("0.05"),
        D("0.01"),
        True,
    )
    assert (await g.usdc_network("bsc")).fee == D(0)
    assert await g.withdraw_usdc("0x" + "1" * 40, D("12.5")) == "w123"
    body = calls[-1][3]
    assert body["chain"] == "ARBEVM" and body["amount"] == "12.5" and body["currency"] == "USDC"


async def test_wrong_contract_is_refused():
    g = Gate("k", "s")
    bad = [{**CHAINS[0], "contract_address": "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8"}]
    fake(g, {("GET", "/wallet/currency_chains"): bad, ("GET", "/wallet/withdraw_status"): []}, [])
    with pytest.raises(ExchangeError):
        await g.usdc_network()


async def test_withdrawal_status_mapping():
    g = Gate("k", "s")
    rows = [
        {"id": "a", "status": "DONE"},
        {"id": "b", "status": "CANCEL"},
        {"id": "c", "status": "PEND"},
    ]
    fake(g, {("GET", "/wallet/withdrawals"): rows}, [])
    assert [await g.withdrawal_status(i) for i in "abcd"] == ["ok", "failed", "pending", "pending"]


def test_signature_matches_the_gate_v4_scheme(monkeypatch):
    import json

    seen = {}

    class Rep:
        status_code = 200

        def json(self):
            return [{"currency": "USDC", "available": "7.5"}]

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, headers=None, content=None):
            seen.update(method=method, url=url, headers=headers, content=content)
            return Rep()

    monkeypatch.setattr("dashboard.exchanges.httpx.AsyncClient", Client)
    monkeypatch.setattr("dashboard.exchanges.time.time", lambda: 1700000000.0)
    import asyncio

    assert asyncio.run(Gate("key1", "sec1").usdc_balance()) == D("7.5")
    pre = "\n".join(
        [
            "GET",
            "/api/v4/spot/accounts",
            "currency=USDC",
            hashlib.sha512(b"").hexdigest(),
            "1700000000",
        ]
    )
    want = hmac.new(b"sec1", pre.encode(), hashlib.sha512).hexdigest()
    assert seen["headers"]["SIGN"] == want and seen["headers"]["KEY"] == "key1"
    assert seen["url"].endswith("/api/v4/spot/accounts?currency=USDC")
    del json
