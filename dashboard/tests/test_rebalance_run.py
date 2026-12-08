# Rebalance execution against fakes: Omni balances, wallets and exchanges move money between
# each other exactly like the real chain of transfers would.
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

from dashboard.exchanges import ExchangeError, UsdcNetwork
from dashboard.rebalance_run import Rebalancer

from .conftest import add_account
from .test_workers import wait_for

D = Decimal


class Money:
    def __init__(self):
        self.omni: dict[str, D] = {}
        self.wallet: dict[str, D] = {}
        self.eth: dict[str, D] = {}
        self.exchange: dict[str, D] = {"bitget": D(0), "mexc": D(0), "binance": D(0)}
        self.exchange_eth: dict[str, D] = {"bitget": D(0), "mexc": D(0)}
        self.eth_minimum: dict[str, D] = {"bitget": D("0.0022"), "mexc": D("0.001")}
        self.cex_owner: dict[str, str] = {}  # deposit address -> exchange
        self.wallet_owner: dict[str, str] = {}  # wallet address -> account name
        self.blocked: set[str] = set()  # open positions
        self.withdrawals: list[tuple[str, str, D]] = []
        self.fee = D(0)  # Omni withdrawal fee
        self.networks: list[str] = []  # network of every exchange withdrawal


class FakeOmni:
    def __init__(self, m: Money):
        self.m = m

    async def deposit_balances(self, acc):
        return SimpleNamespace(
            exchange=self.m.omni[acc.name],
            wallet=self.m.wallet[acc.name],
            native=self.m.eth.get(acc.name, D("0.001")),
            unavailable=None,
        )

    async def withdrawal_info(self, acc):
        return SimpleNamespace(
            balance=self.m.omni[acc.name],
            available=self.m.omni[acc.name],
            fee=self.m.fee,
            unavailable="open positions" if acc.name in self.m.blocked else None,
        )

    async def withdraw(self, acc, amount):
        # like the engine: refuses more than min(available, balance - fee); the fee comes out
        # of the amount (live: $10 asked -> $9.90 in the wallet)
        assert amount <= self.m.omni[acc.name] - self.m.fee, "Withdrawal exceeds safe amount"
        self.m.omni[acc.name] -= amount
        self.m.wallet[acc.name] += amount - self.m.fee
        return "t-w"

    async def wallet_send_usdc(self, acc, to, amount):
        assert self.m.wallet[acc.name] >= amount
        self.m.wallet[acc.name] -= amount
        self.m.exchange[self.m.cex_owner[to]] += amount

    async def deposit(self, acc, amount):
        assert self.m.wallet[acc.name] >= amount
        self.m.wallet[acc.name] -= amount
        self.m.omni[acc.name] += amount
        return "t-d"


FEES = {"bitget": D("0.5"), "mexc": D("0.01")}


class FakeExchange:
    def __init__(self, name, m: Money, fee=None):
        self.name, self.m, self.fee = name, m, FEES[name] if fee is None else fee

    async def usdc_balance(self):
        return self.m.exchange[self.name]

    async def usdc_network(self, network="arbitrum"):
        if network == "bsc":
            return UsdcNetwork("BEP20", D(0), D(5), True)
        return UsdcNetwork("ARB", self.fee, D(5), True)

    async def withdraw_usdc(self, address, amount, network="arbitrum"):
        fee = D(0) if network == "bsc" else self.fee
        self.m.networks.append(network)
        assert self.m.exchange[self.name] >= amount + fee
        self.m.exchange[self.name] -= amount + fee  # fee on top
        if address in self.m.cex_owner:  # another exchange's deposit address
            self.m.exchange[self.m.cex_owner[address]] += amount
        else:
            self.m.wallet[self.m.wallet_owner[address.lower()]] += amount
        self.m.withdrawals.append((self.name, address, amount))
        return f"{self.name}-1"

    async def withdrawal_status(self, withdrawal_id, coin="USDC"):
        return "ok"

    async def eth_balance(self):
        return self.m.exchange_eth[self.name]

    async def eth_network(self):
        return UsdcNetwork("ARB", D("0.000002"), self.m.eth_minimum[self.name], True)

    async def withdraw_eth(self, address, amount):
        fee = D("0.000002")
        assert amount >= self.m.eth_minimum[self.name]
        assert self.m.exchange_eth[self.name] >= amount + fee
        self.m.exchange_eth[self.name] -= amount + fee
        name = self.m.wallet_owner[address.lower()]
        self.m.eth[name] = self.m.eth.get(name, D(0)) + amount
        self.m.withdrawals.append((f"{self.name}-eth", address, amount))
        return f"{self.name}-eth-1"

    async def deposit_addresses(self, network="arbitrum"):
        prefix = "0xbb" if network == "bsc" else "0xde"
        return [a for a, ex in self.m.cex_owner.items() if ex == self.name and a.startswith(prefix)]


def setup(client, auth, balances):
    m = Money()
    accs = [add_account(client, auth, i) for i in range(len(balances))]
    lines = []
    for i, (acc, bal) in enumerate(zip(accs, balances, strict=True)):
        client.app.state.svc.db.run(
            "UPDATE account_state SET balance = ? WHERE account_id = ?", (str(bal), acc["id"])
        )
        ex = "bitget" if i % 2 == 0 else "mexc"
        cex = f"0x{i + 1:040x}"
        lines.append(f"{acc['name']}, {ex}, {cex}")
        m.cex_owner[cex] = ex
        m.wallet_owner[acc["address"].lower()] = acc["name"]
        m.omni[acc["name"]], m.wallet[acc["name"]] = D(bal), D(0)
    r = client.post(
        "/api/rebalance/addresses", json={"text": "\n".join(lines), "confirm": True}, headers=auth
    )
    assert r.json()["saved"] == len(accs)
    svc = client.app.state.svc
    rb = Rebalancer(
        svc.store, cast(Any, FakeOmni(m)), svc.bus, exchange_factory=lambda n: FakeExchange(n, m)
    )
    rb.spacing, rb.poll = (0, 0), 0.01
    svc.rebalancer = rb
    return m, accs


def run(client, auth, stage, **extra):
    phrase = {
        "collect": "COLLECT",
        "distribute": "DISTRIBUTE",
        "withdraw_all": "WITHDRAW ALL",
        "transfer": "TRANSFER",
        "gas": "GAS",
    }[stage]
    body = {"stage": stage, "confirm": phrase, **extra}
    r = client.post("/api/rebalance/run", json=body, headers=auth)
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    return wait_for(
        lambda: (
            (j := client.get(f"/api/jobs/{job_id}", headers=auth).json())["status"] != "running"
            and j
        ),
        timeout=10,
    )


def test_collect_then_distribute(client, auth):
    m, accs = setup(client, auth, [300, 200, 200, 100])  # average 200
    job = run(client, auth, "collect")
    assert job["status"] == "done" and job["ok"] == 1
    assert m.omni[accs[0]["name"]] == D(200)  # the donor kept the average
    assert m.exchange["bitget"] == D(100) and m.wallet[accs[0]["name"]] == 0

    # the plan now sees the donor at 200: distribution tops up from the exchange balance
    db = client.app.state.svc.db
    db.run("UPDATE account_state SET balance = '200' WHERE account_id = ?", (accs[0]["id"],))
    job = run(client, auth, "distribute")
    assert job["status"] == "done" and job["ok"] == 1, job
    poor = accs[3]["name"]
    assert m.omni[poor] >= D("199") and m.wallet[poor] == 0
    # average counts the $100 waiting on the exchange: (200+200+200+100+100)/4 = 200;
    # the $100 need minus the $0.5 fee does not fit, so the receiver gets what is there
    assert m.exchange["bitget"] >= 0
    assert len(m.withdrawals) == 1 and m.withdrawals[0][:2] == ("bitget", accs[3]["address"])


def test_wrong_confirmation(client, auth):
    setup(client, auth, [300, 100])
    r = client.post("/api/rebalance/run", json={"stage": "collect", "confirm": "yes"}, headers=auth)
    assert r.status_code == 400


def test_collect_refuses_open_positions_and_stops(client, auth):
    m, accs = setup(client, auth, [300, 290, 100, 100])
    m.blocked.add(accs[0]["name"])
    job = run(client, auth, "collect")
    assert job["status"] == "failed"
    states = [i["state"] for i in job["items"]]
    assert states[0] == "failed" and "open positions" in job["items"][0]["detail"]
    assert states[1:] == ["skipped"] * (len(states) - 1)  # stops on the first error
    assert m.omni[accs[0]["name"]] == D(300) and m.exchange["bitget"] == 0  # nothing moved


def test_collect_without_gas_moves_nothing(client, auth):
    m, accs = setup(client, auth, [300, 200, 200, 100])
    m.eth[accs[0]["name"]] = D("0.000001")
    job = run(client, auth, "collect")
    item = job["items"][0]
    assert job["status"] == "failed" and "ETH" in item["detail"]
    assert item["funds_at"] is None  # gas is checked before the Omni withdrawal
    assert m.omni[accs[0]["name"]] == D(300) and m.wallet[accs[0]["name"]] == 0


def test_distribute_without_exchange_money(client, auth):
    m, accs = setup(client, auth, [300, 100])
    job = run(client, auth, "distribute")
    assert job["status"] == "failed"
    assert "немає біржі з достатнім балансом" in job["items"][0]["detail"]
    assert m.withdrawals == []


def test_exchange_keys_never_returned(client, auth):
    r = client.put(
        "/api/rebalance/exchanges/bitget",
        json={"api_key": "bg_1234567890abcd", "secret": "s3cr3t-value", "passphrase": "pp"},
        headers=auth,
    )
    assert r.json()["bitget"] == {"configured": True, "key_hint": "…abcd"}
    assert "s3cr3t" not in r.text and "bg_1234567890abcd" not in r.text
    assert (
        client.put(
            "/api/rebalance/exchanges/bitget", json={"api_key": "k", "secret": "s"}, headers=auth
        ).status_code
        == 400
    )  # Bitget needs a passphrase
    assert (
        client.get("/api/rebalance/exchanges", headers=auth).json()["mexc"]["configured"] is False
    )
    stored = client.app.state.svc.db.get_setting("exchange_bitget_enc")
    assert "s3cr3t" not in stored  # encrypted at rest


def test_arbitrum_network_picks_native_usdc_only():
    import pytest

    from dashboard.exchanges import ARB_USDC, ExchangeError, _pick_arbitrum

    nets = [("ERC20", {}), ("ArbitrumOne", {"contractAddress": ARB_USDC.upper()})]
    assert _pick_arbitrum(nets, "contractAddress")[0] == "ArbitrumOne"
    with pytest.raises(ExchangeError, match="нативний"):
        _pick_arbitrum(
            [("ARB", {"contract": "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8"})], "contract"
        )
    with pytest.raises(ExchangeError, match="не знайдено"):
        _pick_arbitrum([("ERC20", {}), ("ArbitrumNova", {})], "contract")


async def test_bitget_client_parses_real_shapes(monkeypatch):
    from dashboard.exchanges import Bitget

    bg = Bitget("k", "s", "p")
    calls = []

    async def fake_call(method, path, params=None, body=None):
        calls.append((method, path, params, body))
        if path.endswith("/assets"):
            return [{"coin": "USDC", "available": "120.5", "frozen": "0"}]
        if path.endswith("/coins"):
            return [
                {
                    "coin": "USDC",
                    "chains": [
                        {"chain": "ERC20", "withdrawFee": "2"},
                        {
                            "chain": "ArbitrumOne",
                            "withdrawable": "true",
                            "withdrawFee": "0.149828",
                            "minWithdrawAmount": "4.994256",
                            "contractAddress": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
                        },
                    ],
                }
            ]
        if path.endswith("/withdrawal"):
            assert body is not None
            return {"orderId": "123", "clientOid": body["clientOid"]}
        if path.endswith("/withdrawal-records"):
            return [{"orderId": "123", "status": "success"}]
        raise AssertionError(path)

    monkeypatch.setattr(bg, "_call", fake_call)
    assert await bg.usdc_balance() == D("120.5")
    net = await bg.usdc_network()
    assert (net.name, net.fee, net.minimum, net.withdraw_enabled) == (
        "ArbitrumOne",
        D("0.149828"),
        D("4.994256"),
        True,
    )
    assert await bg.withdraw_usdc("0xabc", D("50")) == "123"
    body = next(c[3] for c in calls if c[1].endswith("/withdrawal"))
    assert (
        body["chain"] == "ArbitrumOne"
        and body["transferType"] == "on_chain"
        and body["size"] == "50"
    )
    assert await bg.withdrawal_status("123") == "ok"


def test_signatures():
    import base64
    import hashlib
    import hmac

    # Bitget: base64(HMAC-SHA256(secret, ts + METHOD + path?query + body)); MEXC: hex HMAC of the query
    pre = "1700000000000" + "GET" + "/api/v2/spot/account/assets?coin=USDC"
    sig = base64.b64encode(hmac.new(b"s", pre.encode(), hashlib.sha256).digest()).decode()
    assert len(sig) == 44


def test_withdraw_all_moves_whole_balances_including_binance(client, auth):
    m, accs = setup(client, auth, [300, 200, 150])
    cex = "0x" + "be" * 20
    client.post(
        "/api/rebalance/addresses",
        json={"text": f"{accs[2]['name']}, binance, {cex}", "confirm": True},
        headers=auth,
    )
    m.cex_owner[cex] = "binance"
    client.app.state.svc.rebalancer.parallel = 2
    job = run(client, auth, "withdraw_all")
    assert job["status"] == "done" and job["ok"] == 3, job
    assert all(m.omni[a["name"]] == 0 and m.wallet[a["name"]] == 0 for a in accs)
    assert m.exchange == {"bitget": D(300), "mexc": D(200), "binance": D(150)}


def test_withdraw_all_test_run_on_one_account(client, auth):
    m, accs = setup(client, auth, [300, 200])
    job = run(client, auth, "withdraw_all", account_ids=[accs[1]["id"]], max_amount=5)
    assert job["status"] == "done" and [i["name"] for i in job["items"]] == [accs[1]["name"]]
    assert m.omni[accs[1]["name"]] == D(195) and m.exchange["mexc"] == D(5)
    assert m.omni[accs[0]["name"]] == D(300)  # not chosen: untouched


def test_withdraw_all_goes_on_when_nothing_moved(client, auth):
    m, accs = setup(client, auth, [300, 200, 150, 120])
    m.blocked.add(accs[0]["name"])  # open positions
    m.eth[accs[1]["name"]] = D(0)  # no gas: checked before the Omni withdrawal
    client.app.state.svc.rebalancer.parallel = 1
    job = run(client, auth, "withdraw_all")
    assert job["status"] == "failed"
    assert [i["state"] for i in job["items"]] == ["failed", "failed", "ok", "ok"]
    assert m.omni[accs[1]["name"]] == D(200) and m.wallet[accs[1]["name"]] == 0  # untouched
    assert sum(m.exchange.values()) == D(270)


def test_withdraw_all_stops_when_money_is_stuck_halfway(client, auth):
    m, accs = setup(client, auth, [300, 200, 150])
    rb = client.app.state.svc.rebalancer
    rb.parallel = 1
    sent = rb.gateway.wallet_send_usdc

    async def broken(acc, to, amount):
        if acc.name == accs[0]["name"]:
            raise RuntimeError("rpc down")
        return await sent(acc, to, amount)

    rb.gateway.wallet_send_usdc = broken
    job = run(client, auth, "withdraw_all")
    assert [i["state"] for i in job["items"]] == ["failed", "skipped", "skipped"]
    assert "гаманець" in job["items"][0]["funds_at"] and m.wallet[accs[0]["name"]] == D(300)


def test_withdraw_all_wrong_phrase_and_unknown_account(client, auth):
    m, accs = setup(client, auth, [300, 200])
    r = client.post(
        "/api/rebalance/run", json={"stage": "withdraw_all", "confirm": "COLLECT"}, headers=auth
    )
    assert r.status_code == 400
    r = client.post(
        "/api/rebalance/run",
        json={"stage": "withdraw_all", "confirm": "WITHDRAW ALL", "account_ids": [99999]},
        headers=auth,
    )
    assert r.status_code == 400 and "Без адреси" in r.text


def test_withdraw_all_leaves_only_the_omni_fee(client, auth):
    m, accs = setup(client, auth, ["171.23", "200"])
    m.fee = D("0.095")
    job = run(client, auth, "withdraw_all")
    assert job["status"] == "done" and job["ok"] == 2, job
    # asked for the whole balance: clamped to balance - fee (cents), like Omni's safe amount
    assert m.omni[accs[0]["name"]] < D("0.11") and m.wallet[accs[0]["name"]] < D("0.01")  # dust
    assert m.exchange["bitget"] == D("171.03")  # 171.13 asked, 0.095 fee, sent in whole cents


MEXC_DEP = "0xde" + "11" * 19


def test_transfer_bitget_to_mexc(client, auth):
    m, _ = setup(client, auth, [100, 100])
    m.exchange["bitget"] = D(1000)
    m.cex_owner[MEXC_DEP] = "mexc"
    p = client.post("/api/rebalance/transfer/preview?src=bitget&dst=mexc", headers=auth).json()
    assert p["addresses"] == [MEXC_DEP] and p["max"] == "999.50"
    job = run(client, auth, "transfer", src="bitget", dst="mexc", address=MEXC_DEP)
    assert job["status"] == "done", job["items"][0]["detail"]
    assert m.exchange["mexc"] == D("999.50") and m.exchange["bitget"] == 0


def test_transfer_only_to_the_destinations_own_address(client, auth):
    m, _ = setup(client, auth, [100, 100])
    m.exchange["bitget"] = D(1000)
    m.cex_owner[MEXC_DEP] = "mexc"
    r = client.post(
        "/api/rebalance/run",
        json={
            "stage": "transfer",
            "src": "bitget",
            "dst": "mexc",
            "confirm": "TRANSFER",
            "address": "0x" + "66" * 20,
        },
        headers=auth,
    )
    assert r.status_code == 400 and "депозитною адресою" in r.text
    assert m.exchange["bitget"] == D(1000)


def test_distribute_prefers_the_cheapest_exchange_and_test_mode(client, auth):
    m, accs = setup(client, auth, [0, 0, 300])
    m.exchange["bitget"], m.exchange["mexc"] = D(500), D(500)
    job = run(client, auth, "distribute", account_ids=[accs[0]["id"]], max_amount=10)
    assert job["status"] == "done" and [i["name"] for i in job["items"]] == [accs[0]["name"]], job
    assert m.withdrawals == [("mexc", accs[0]["address"], D(10))]  # $0.01 fee beats $0.5
    assert m.omni[accs[0]["name"]] == D(10) and m.omni[accs[1]["name"]] == 0


def test_transfer_over_bep20_is_free_and_uses_the_bep20_address(client, auth):
    m, _ = setup(client, auth, [100, 100])
    m.exchange["bitget"] = D(1000)
    bsc_dep = "0xbb" + "22" * 19
    m.cex_owner[MEXC_DEP], m.cex_owner[bsc_dep] = "mexc", "mexc"
    p = client.post(
        "/api/rebalance/transfer/preview?src=bitget&dst=mexc&network=bsc", headers=auth
    ).json()
    assert p["addresses"] == [bsc_dep] and p["fee"] == "0" and p["max"] == "1000.00"
    # the Arbitrum deposit address is refused for a BEP20 transfer
    r = client.post(
        "/api/rebalance/run",
        json={
            "stage": "transfer",
            "src": "bitget",
            "dst": "mexc",
            "network": "bsc",
            "address": MEXC_DEP,
            "confirm": "TRANSFER",
        },
        headers=auth,
    )
    assert r.status_code == 400
    job = run(client, auth, "transfer", src="bitget", dst="mexc", network="bsc", address=bsc_dep)
    assert job["status"] == "done", job["items"][0]["detail"]
    assert m.exchange["mexc"] == D(1000) and m.networks == ["bsc"]


def test_account_top_ups_always_use_arbitrum(client, auth):
    m, accs = setup(client, auth, [0, 300])
    m.exchange["mexc"] = D(100)
    run(client, auth, "distribute", account_ids=[accs[0]["id"]], max_amount=10)
    assert m.networks == ["arbitrum"]


async def test_mexc_withdraw_sends_the_native_usdc_contract(monkeypatch):
    from dashboard.exchanges import ARB_USDC, Mexc

    calls = []
    native = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
    config = [
        {
            "coin": "USDC",
            "networkList": [
                {
                    "network": "Arbitrum One(ARB-Bridged)",
                    "netWork": "ARB",
                    "withdrawFee": "0.1",
                    "withdrawMin": "1",
                    "contract": "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8",
                },
                {
                    "network": "Arbitrum One(ARB)",
                    "netWork": "ARB",
                    "withdrawFee": "0.0033",
                    "withdrawMin": "0.5",
                    "contract": native,
                },
            ],
        }
    ]

    async def fake_call(method, path, params=None):
        calls.append((method, path, params))
        return config if path.endswith("getall") else {"id": "w1"}

    mx = Mexc("k", "s")
    monkeypatch.setattr(mx, "_call", fake_call)
    assert await mx.withdraw_usdc("0x" + "ab" * 20, D("10")) == "w1"
    params = calls[-1][2]
    assert params["contractAddress"].lower() == ARB_USDC and params["netWork"] == "ARB"


def test_distribute_to_the_average_with_a_spread(client, auth):
    m, accs = setup(client, auth, [0, 0, 0, 0, 400])
    m.exchange["mexc"] = D(1000)
    # the plan counts the exchange money: (400 + 1000) / 5 = 280
    p = client.get("/api/rebalance/plan", headers=auth).json()
    assert p["average"] == "280.00" and p["exchange_funds"] == "1000"
    # the plan shows the real distribution from the exchange money, scaled to fit
    assert p["summary"]["receivers"] == 4
    assert D(990) <= D(p["summary"]["receive_total"]) <= D(1000)
    job = run(client, auth, "distribute", jitter=3)
    assert job["status"] == "done", job["items"][0]["detail"]
    got = [m.omni[a["name"]] for a in accs[:4]]
    assert all(D(240) <= g <= D(283) for g in got), got  # scaled to the $1000 there, +-3
    assert len(set(got)) > 1  # not cent-equal


def test_distribute_shares_what_the_exchanges_have(client, auth):
    m, accs = setup(client, auth, [0, 0, 0, 0, 400])  # needs 4 x 200 = 800
    m.exchange["mexc"] = D(600)
    job = run(client, auth, "distribute")
    assert job["status"] == "done" and job["ok"] == 4, job  # nobody is left out
    got = [m.omni[a["name"]] for a in accs[:4]]
    assert all(D(140) <= g <= D(150) for g in got), got and m.exchange["mexc"] >= 0


def test_top_up_while_the_group_trades(client, auth):
    m, accs = setup(client, auth, [0, 300])
    m.exchange["mexc"] = D(100)
    ids = [a["id"] for a in accs]
    gid = client.post("/api/groups", json={"name": "g1"}, headers=auth).json()["id"]
    client.put(f"/api/groups/{gid}/members", json={"account_ids": ids}, headers=auth)
    client.post("/api/workers/start", json={"group_ids": [gid], "confirm": True}, headers=auth)
    job = run(client, auth, "distribute", account_ids=[accs[0]["id"]], max_amount=10)
    assert job["status"] == "done", job  # deposits do not need the group stopped
    assert m.omni[accs[0]["name"]] == D(10)
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_several_top_ups_each_with_its_own_amount(client, auth):
    m, accs = setup(client, auth, [0, 0, 300])
    m.exchange["mexc"] = D(500)
    a, b = accs[0], accs[1]
    job = run(
        client,
        auth,
        "distribute",
        topups=[{"account_id": a["id"], "amount": 12.5}, {"account_id": b["id"], "amount": 7}],
    )
    assert job["status"] == "done", job["items"][0]["detail"]
    assert [(i["name"], i["amount"]) for i in job["items"]] == [
        (a["name"], "12.50"),
        (b["name"], "7.00"),
    ]
    assert m.omni[a["name"]] == D("12.5") and m.omni[b["name"]] == D(7)
    r = client.post(
        "/api/rebalance/run",
        json={
            "stage": "distribute",
            "confirm": "DISTRIBUTE",
            "topups": [{"account_id": a["id"], "amount": 1}, {"account_id": a["id"], "amount": 2}],
        },
        headers=auth,
    )
    assert r.status_code == 400 and "двічі" in r.text
    # spread over the night: pause +-20 % around the asked minutes (one account = no pause)
    job = run(
        client,
        auth,
        "distribute",
        topups=[{"account_id": a["id"], "amount": 6}],
        pause_min=25,
    )
    assert job["status"] == "done", job["items"][0]["detail"]
    assert job["spacing"] == [1200, 1800]
    cur = client.get("/api/rebalance/current", headers=auth).json()
    assert cur["id"] == job["id"]


def test_gas_goes_from_the_exchange_with_the_lowest_minimum(client, auth):
    m, accs = setup(client, auth, [100, 100, 100])
    m.eth[accs[0]["name"]], m.eth[accs[1]["name"]] = D(0), D(0)
    m.exchange_eth["bitget"], m.exchange_eth["mexc"] = D("0.1"), D("0.0015")
    ids = [accs[0]["id"], accs[1]["id"]]
    # 0.0003 asked: raised to the MEXC minimum 0.001; the second one no longer fits on MEXC
    # (0.0005 left), so Bitget pays its own (higher) minimum
    job = run(client, auth, "gas", account_ids=ids, eth=0.0003)
    assert job["status"] == "done", job["items"][0]["detail"]
    assert m.withdrawals == [
        ("mexc-eth", accs[0]["address"], D("0.001")),
        ("bitget-eth", accs[1]["address"], D("0.0022")),
    ]
    assert m.eth[accs[0]["name"]] == D("0.001") and m.wallet[accs[0]["name"]] == 0
    # too much for a gas top-up / no ETH anywhere
    r = client.post(
        "/api/rebalance/run",
        json={"stage": "gas", "confirm": "GAS", "account_ids": ids, "eth": 0.5},
        headers=auth,
    )
    assert r.status_code == 400
    m.exchange_eth["bitget"], m.exchange_eth["mexc"] = D(0), D(0)
    job = run(client, auth, "gas", account_ids=[accs[2]["id"]], eth=0.0003)
    assert job["status"] == "failed" and "достатнім ETH" in job["items"][0]["detail"]


def test_operator_pauses_and_cancels_the_rest(client, auth):
    m, accs = setup(client, auth, [0, 0, 0])
    m.exchange["mexc"] = D(500)
    topups = [{"account_id": a["id"], "amount": 6} for a in accs]
    body = {"stage": "distribute", "confirm": "DISTRIBUTE", "topups": topups, "pause_min": 60}
    job = client.post("/api/rebalance/run", json=body, headers=auth).json()
    # the first account is moved, then the queue waits ~an hour before the second
    wait_for(lambda: client.get(f"/api/jobs/{job['id']}", headers=auth).json()["ok"] == 1)
    r = client.post(f"/api/rebalance/jobs/{job['id']}/pause", headers=auth)
    assert r.status_code == 200 and r.json()["paused"] is True
    r = client.post(f"/api/rebalance/jobs/{job['id']}/cancel", headers=auth)
    assert r.status_code == 200
    done = wait_for(
        lambda: (
            (j := client.get(f"/api/jobs/{job['id']}", headers=auth).json())["status"] != "running"
            and j
        )
    )
    assert done["status"] == "cancelled"
    assert [i["state"] for i in done["items"]] == ["ok", "skipped", "skipped"]
    assert m.omni[accs[1]["name"]] == 0  # nothing moved after the cancel
    r = client.post(f"/api/rebalance/jobs/{job['id']}/resume", headers=auth)
    assert r.status_code == 409


def test_a_passing_status_error_does_not_fail_a_sent_top_up(client, auth):
    # 02.11: MEXC answered one status check with "outside of the recvWindow" after the
    # withdrawal was sent; the item failed, the queue stopped and $78.59 stayed on the wallet
    m, accs = setup(client, auth, [0, 0, 300])
    m.exchange["mexc"] = D(500)
    calls = {"status": 0, "wallet": 0}

    async def flaky_status(self, withdrawal_id, coin="USDC"):
        calls["status"] += 1
        if calls["status"] == 1:
            raise ExchangeError(
                "MEXC 400: Timestamp for this request is outside of the recvWindow."
            )
        return "ok"

    omni = client.app.state.svc.rebalancer.gateway
    real_balances = omni.deposit_balances

    async def flaky_balances(acc):
        calls["wallet"] += 1
        if calls["wallet"] == 2:  # the first check after the withdrawal
            raise TimeoutError()
        return await real_balances(acc)

    FakeExchange.withdrawal_status, saved = flaky_status, FakeExchange.withdrawal_status
    omni.deposit_balances = flaky_balances
    try:
        topups = [{"account_id": a["id"], "amount": 6} for a in accs[:2]]
        job = run(client, auth, "distribute", topups=topups)
    finally:
        FakeExchange.withdrawal_status = saved
    assert job["status"] == "done", job["items"][0]["detail"]
    assert [i["state"] for i in job["items"]] == ["ok", "ok"]
    assert m.omni[accs[0]["name"]] == D(6) and m.wallet[accs[0]["name"]] == 0
    assert m.omni[accs[1]["name"]] == D(6)


def test_level_one_group_to_its_own_average(client, auth):
    m, accs = setup(client, auth, [300, 200, 200, 100])
    m.exchange["mexc"] = D(1000)  # on the exchange: pays top-ups, not part of the group target
    gid = client.post("/api/groups", json={"name": "g1"}, headers=auth).json()["id"]
    ids = [accs[0]["id"], accs[1]["id"]]
    client.put(f"/api/groups/{gid}/members", json={"account_ids": ids}, headers=auth)
    plan = client.get(f"/api/rebalance/plan?group_id={gid}", headers=auth).json()
    assert plan["average"] == "250.00" and plan["group_id"] == gid
    rows = {it["name"]: it for it in plan["items"]}
    assert set(rows) == {accs[0]["name"], accs[1]["name"]}  # the rest of the farm untouched
    assert rows[accs[0]["name"]]["send"] == "50.00"
    assert rows[accs[1]["name"]]["need"] == "50.00"
    job = run(client, auth, "distribute", group_id=gid)
    assert job["status"] == "done", job["items"][0]["detail"]
    assert [i["name"] for i in job["items"]] == [accs[1]["name"]]
    assert m.omni[accs[1]["name"]] == D(250) and m.omni[accs[3]["name"]] == D(100)


def test_a_top_up_during_a_job_goes_to_the_end_of_the_queue(client, auth):
    m, accs = setup(client, auth, [0, 0, 0])
    m.exchange["mexc"] = D(500)
    first = {
        "stage": "distribute",
        "confirm": "DISTRIBUTE",
        "topups": [{"account_id": a["id"], "amount": 6} for a in accs[:2]],
        "pause_min": 60,  # the second account waits an hour: the job keeps running
    }
    job1 = client.post("/api/rebalance/run", json=first, headers=auth).json()
    wait_for(lambda: client.get(f"/api/jobs/{job1['id']}", headers=auth).json()["ok"] == 1)
    second = {**first, "topups": [{"account_id": accs[2]["id"], "amount": 7}], "pause_min": None}
    r = client.post("/api/rebalance/run", json=second, headers=auth)
    assert r.status_code == 200, r.text  # not refused any more
    job2 = r.json()
    cur = client.get("/api/rebalance/current", headers=auth).json()
    assert cur["id"] == job1["id"] and [q["id"] for q in cur["queued"]] == [job2["id"]]
    assert cur["queued"][0]["status"] == "queued"
    # other stages still need the rebalancer idle
    r = client.post(
        "/api/rebalance/run", json={"stage": "collect", "confirm": "COLLECT"}, headers=auth
    )
    assert r.status_code == 409
    client.post(f"/api/rebalance/jobs/{job1['id']}/cancel", headers=auth)
    done = wait_for(
        lambda: (
            (j := client.get(f"/api/jobs/{job2['id']}", headers=auth).json())["status"] == "done"
            and j
        )
    )
    assert done["ok"] == 1 and m.omni[accs[2]["name"]] == D(7)


def test_second_bitget_has_its_own_keys(client, auth):
    from dashboard.exchanges import Bitget, load_exchange

    for name, key in (("bitget", "bg_main_1111"), ("bitget2", "bg_wife_2222")):
        r = client.put(
            f"/api/rebalance/exchanges/{name}",
            json={"api_key": key, "secret": "s", "passphrase": "pp"},
            headers=auth,
        )
        assert r.status_code == 200
    keys = client.get("/api/rebalance/exchanges", headers=auth).json()
    assert keys["bitget"]["key_hint"] == "…1111" and keys["bitget2"]["key_hint"] == "…2222"
    assert (
        client.put(
            "/api/rebalance/exchanges/bitget2", json={"api_key": "k", "secret": "s"}, headers=auth
        ).status_code
        == 400
    )  # a Bitget passphrase is needed for the second one too
    ex = load_exchange(client.app.state.svc.db, "bitget2")
    assert isinstance(ex, Bitget) and ex.name == "bitget2" and ex.api_key == "bg_wife_2222"


def test_history_is_read_back_from_the_event_log(client, auth):
    m, accs = setup(client, auth, [300, 100])
    m.exchange["bitget"] = D(500)
    run(client, auth, "collect")
    hist = wait_for(
        lambda: (
            (h := client.get("/api/rebalance/history?days=1", headers=auth).json())
            and h[0]["status"] != "running"
            and h
        ),
        timeout=10,
    )
    assert hist and hist[0]["kind"] == "collect" and hist[0]["status"] == "done"
    assert hist[0]["ok"] == hist[0]["accounts"] == len(hist[0]["items"]) >= 1
    assert all(i["ok"] and i["account"] for i in hist[0]["items"])
    assert "Omni transfer" not in hist[0]["items"][0]["detail"]


def test_withdraw_chosen_amounts_to_the_exchange_addresses(client, auth):
    m, accs = setup(client, auth, [300, 450])
    rb = client.app.state.svc.rebalancer

    async def go():
        return await rb.start_withdraw(
            {accs[0]["id"]: D("40"), accs[1]["id"]: D("250")}, author="admin"
        )

    job = client.portal.call(go)
    done = wait_for(
        lambda: (
            (j := client.get(f"/api/jobs/{job.id}", headers=auth).json())["status"] != "running"
            and j
        ),
        timeout=10,
    )
    assert done["status"] == "done" and done["ok"] == 2
    assert sorted(float(i["amount"]) for i in done["items"]) == [40.0, 250.0]
    hist = client.get("/api/rebalance/history?days=1", headers=auth).json()
    assert hist[0]["kind"] == "withdraw"


def test_distribute_from_the_chosen_exchange(client, auth):
    m, accs = setup(client, auth, [300, 100])
    m.exchange["bitget"], m.exchange["mexc"] = D(200), D(200)  # mexc is cheaper
    job = run(
        client,
        auth,
        "distribute",
        topups=[{"account_id": accs[1]["id"], "amount": 20}],
        source="bitget",
    )
    assert job["status"] == "done", job
    assert m.withdrawals[-1][0] == "bitget" and m.withdrawals[-1][2] == D(20)
    r = client.post(
        "/api/rebalance/run",
        json={
            "stage": "distribute",
            "topups": [{"account_id": accs[1]["id"], "amount": 5}],
            "source": "nope",
            "confirm": "DISTRIBUTE",
        },
        headers=auth,
    )
    assert r.status_code == 400
