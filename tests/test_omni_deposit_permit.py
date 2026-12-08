# Omni deposit since Nov 2026: the permit template is /on_chain/v2/permit/template and the signed
# permit is sent with insert_pending_transfer (the old /on_chain/permit* endpoints answer 404).
import time
from decimal import Decimal

import pytest
from eth_account import Account

from clients.omni import ARBITRUM, USDC, USDC_PERMIT_FIELDS, OmniClient, OmniSettlementPool
from lib.http import ApiError

POOL = OmniSettlementPool(id="pool-1", pool_address="0x" + "ab" * 20)


def client(allowance: int, spender: str | None = None):
    c = OmniClient.__new__(OmniClient)
    c.account = Account.create()
    c.address = c.account.address
    calls: list[tuple[str, str, dict]] = []

    async def _call(method, path, json=None, **kw):
        calls.append((method, path, json or {}))
        if path == "/on_chain/usdc/allowance":
            return hex(allowance)
        if path == "/on_chain/v2/permit/template":
            value = int(Decimal(json["allowance"]["value"]).scaleb(USDC.decimals))
            return {
                "primaryType": "Permit",
                "domain": {
                    "name": "USD Coin",
                    "version": "2",
                    "chainId": hex(ARBITRUM.chain_id),
                    "verifyingContract": USDC.address,
                },
                "types": {
                    "EIP712Domain": [
                        {"name": "name", "type": "string"},
                        {"name": "version", "type": "string"},
                        {"name": "chainId", "type": "uint256"},
                        {"name": "verifyingContract", "type": "address"},
                    ],
                    "Permit": [{"name": n, "type": t} for n, t in USDC_PERMIT_FIELDS],
                },
                "message": {
                    "owner": c.address,
                    "spender": spender or POOL.pool_address,
                    "value": hex(value),
                    "nonce": "0x0",
                    "deadline": hex(int(time.time()) + 200),
                },
            }
        if path == "/transfers/insert_pending_transfer":
            return {"id": "t-1"}
        raise AssertionError(f"unexpected call {path}")

    c._call = _call  # type: ignore[method-assign]
    return c, calls


async def test_short_allowance_signs_a_v2_permit_and_sends_it_with_the_deposit():
    c, calls = client(allowance=0)
    permit = await c.ensure_deposit_allowance(POOL, Decimal("12.5"))
    assert permit and permit["signature"].startswith("0x")
    assert await c.create_deposit(POOL, Decimal("12.5"), permit) == "t-1"
    paths = [p for _, p, _ in calls]
    assert "/on_chain/v2/permit/template" in paths and "/on_chain/permit" not in paths
    template = next(j for _, p, j in calls if p == "/on_chain/v2/permit/template")
    assert "pool_address" not in template
    body = next(j for _, p, j in calls if p == "/transfers/insert_pending_transfer")
    assert body["permit"] is permit and body["transfer_type"] == "deposit"
    assert body["target_pool_location"] == "pool-1" and body["qty"] == "12.500000"


async def test_enough_allowance_needs_no_permit():
    c, calls = client(allowance=10**12)
    assert await c.ensure_deposit_allowance(POOL, Decimal("5")) is None
    await c.create_deposit(POOL, Decimal("5"), None)
    body = next(j for _, p, j in calls if p == "/transfers/insert_pending_transfer")
    assert "permit" not in body


async def test_a_permit_for_another_spender_is_refused():
    c, _ = client(allowance=0, spender="0x" + "cd" * 20)
    with pytest.raises(ApiError, match="spender"):
        await c.ensure_deposit_allowance(POOL, Decimal("5"))


def test_the_permit_lives_well_over_omnis_300_second_minimum():
    from clients.omni import PERMIT_LIFETIME_SEC

    assert PERMIT_LIFETIME_SEC >= 360  # signing + the request take time; Omni wants >= 300 left
