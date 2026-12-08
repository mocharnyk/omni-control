from decimal import Decimal

from .conftest import add_account

ADDR = "0x" + "ab" * 20


def set_balance(client, account_id, balance):
    client.app.state.svc.db.run(
        "UPDATE account_state SET balance = ? WHERE account_id = ?", (str(balance), account_id)
    )


def setup(client, auth, balances, with_addresses=True):
    accs = [add_account(client, auth, i) for i in range(len(balances))]
    for acc, bal in zip(accs, balances, strict=True):
        set_balance(client, acc["id"], bal)
    if with_addresses:
        text = "\n".join(
            f"{a['name']}, {'bitget' if i % 2 == 0 else 'mexc'}, 0x{i:040x}"
            for i, a in enumerate(accs)
        )
        r = client.post(
            "/api/rebalance/addresses", json={"text": text, "confirm": True}, headers=auth
        )
        assert r.json()["saved"] == len(accs)
    return accs


def test_addresses_are_all_or_nothing(client, auth):
    a = add_account(client, auth, 1)
    text = f"{a['name']}, bitget, {ADDR}\nnobody, mexc, {ADDR}\n{a['name']} ftx {ADDR}"
    r = client.post("/api/rebalance/addresses", json={"text": text}, headers=auth).json()
    assert [row["error"] for row in r["rows"]] == [
        None,
        "такого account немає",
        "біржа: bitget, bitget2, gate, mexc, binance",
    ]
    r = client.post("/api/rebalance/addresses", json={"text": text, "confirm": True}, headers=auth)
    assert r.status_code == 400  # nothing saved on any error
    saved = client.get("/api/rebalance/addresses", headers=auth).json()
    assert saved[0]["address"] is None
    good = f"{a['name']};MEXC;{ADDR}"
    assert (
        client.post(
            "/api/rebalance/addresses", json={"text": good, "confirm": True}, headers=auth
        ).json()["saved"]
        == 1
    )
    saved = client.get("/api/rebalance/addresses", headers=auth).json()
    assert (saved[0]["exchange"], saved[0]["address"]) == ("mexc", ADDR)


def test_bad_address_rejected(client, auth):
    a = add_account(client, auth, 1)
    r = client.post(
        "/api/rebalance/addresses", json={"text": f"{a['name']}, bitget, 0x123"}, headers=auth
    ).json()
    assert "40 hex" in r["rows"][0]["error"]


def test_plan_towards_average(client, auth):
    setup(client, auth, [300, 260, 200, 150, 140])  # average 210
    p = client.get("/api/rebalance/plan", headers=auth).json()
    assert p["average"] == "210.00"
    by = {it["balance"]: it for it in p["items"]}
    send = sum(Decimal(it["send"]) for it in p["items"])
    receive = sum(Decimal(it["receive"]) for it in p["items"])
    assert Decimal(by["300"]["send"]) > 0 and Decimal(by["140"]["receive"]) > 0
    assert (
        Decimal(by["200"]["send"]) == 0 and Decimal(by["200"]["receive"]) == 0
    )  # within threshold
    # what is distributed never exceeds what is collected minus the fee reserve
    receivers = sum(1 for it in p["items"] if Decimal(it["receive"]) > 0)
    assert receive + Decimal(1) * receivers <= send
    per = p["summary"]["per_exchange"]
    assert sum(Decimal(v["in"]) for v in per.values()) == send
    for v in per.values():
        assert Decimal(v["out"]) <= Decimal(v["in"])


def test_plan_min_mode_never_takes_below_average(client, auth):
    setup(client, auth, [400, 220, 210, 120])  # average 237.50
    p = client.get("/api/rebalance/plan?mode=min&minimum=180", headers=auth).json()
    by = {it["balance"]: it for it in p["items"]}
    assert Decimal(by["120"]["receive"]) > 0
    assert Decimal(by["220"]["send"]) == 0  # below the average: not a donor
    assert Decimal(by["400"]["balance"]) - Decimal(by["400"]["send"]) >= Decimal("237.50")
    assert client.get("/api/rebalance/plan?mode=min", headers=auth).status_code == 400


def test_plan_flags_missing_addresses(client, auth):
    setup(client, auth, [300, 150], with_addresses=False)
    p = client.get("/api/rebalance/plan", headers=auth).json()
    assert p["summary"]["send_total"] == "0"
    assert len(p["summary"]["without_address"]) == 1
    assert all(Decimal(it["receive"]) == 0 for it in p["items"])  # nothing collected, nothing sent


def test_one_address_per_account(client, auth):
    a, b = add_account(client, auth, 1), add_account(client, auth, 2)
    same = f"{a['name']}, bitget, {ADDR}\n{b['name']}, bitget, {ADDR.upper().replace('0X', '0x')}"
    rows = client.post("/api/rebalance/addresses", json={"text": same}, headers=auth).json()["rows"]
    assert rows[1]["error"].startswith("адреса вже вказана для")
    ok = client.post(
        "/api/rebalance/addresses",
        json={"text": f"{a['name']}, bitget, {ADDR}", "confirm": True},
        headers=auth,
    )
    assert ok.json()["saved"] == 1
    # later upload: the address is already bound to the first account
    rows = client.post(
        "/api/rebalance/addresses", json={"text": f"{b['name']}, mexc, {ADDR}"}, headers=auth
    ).json()["rows"]
    assert "прив'язана до" in rows[0]["error"]
    # re-uploading the same binding for the same account is fine
    rows = client.post(
        "/api/rebalance/addresses", json={"text": f"{a['name']}, bitget, {ADDR}"}, headers=auth
    ).json()["rows"]
    assert rows[0]["error"] is None
