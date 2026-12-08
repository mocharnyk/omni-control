from decimal import Decimal as D

from dashboard.withdraw_plan import plan_withdrawal


def accs(groups):
    out, i = [], 0
    for g, balances in groups.items():
        for b in balances:
            i += 1
            out.append({"id": i, "name": f"a{i}", "group": g, "balance": b, "address": "0x1"})
    return out


def takes(plan):
    return {i["name"]: D(i["take"]) for i in plan["items"]}


def test_idle_money_goes_first_and_keeps_capacity():
    # g1 trades at 300 (its minimum): 100 + 50 above it do not trade
    a = accs({"g1": [400, 350, 300], "g2": [250, 250]})
    p = plan_withdrawal(a, D(120), floor=D(200), min_move=D(1))
    assert D(p["total"]) == D(120)
    assert p["capacity_after"] == p["capacity_before"]  # only idle money moved
    t = takes(p)
    assert set(t) <= {"a1", "a2"} and t["a1"] >= t.get("a2", 0)  # the richest first


def test_after_idle_the_richest_groups_come_down_together():
    a = accs({"g1": [400, 400], "g2": [300, 300], "g3": [210, 210]})
    p = plan_withdrawal(a, D(300), floor=D(200), min_move=D(1))
    assert D(p["total"]) == D(300)
    after = {i["name"]: D(i["after"]) for i in p["items"]}
    # g1 down to 300 (200), then g1+g2 together down to 275 (100): even inside the groups
    assert after["a1"] == after["a2"] == after["a3"] == after["a4"] == D(275)
    assert "a5" not in after  # the poorest group is not touched


def test_nobody_below_the_floor_and_short_reported():
    a = accs({"g1": [260, 240]})
    p = plan_withdrawal(a, D(500), floor=D(200), min_move=D(1))
    assert all(D(i["after"]) >= D(200) for i in p["items"])
    assert D(p["total"]) == D(100) and D(p["short"]) == D(400)


def test_small_moves_are_left_out_and_the_sum_still_comes_together():
    a = accs({"g1": [400, 305], "g2": [300, 300]})
    p = plan_withdrawal(a, D(110), floor=D(200), min_move=D(15))
    assert all(D(i["take"]) >= D(15) for i in p["items"])
    assert D(p["total"]) == D(110)


def test_regroup_cuts_the_top_to_one_level():
    a = accs({"g1": [480, 200], "g2": [450, 210]})
    p = plan_withdrawal(a, D(300), floor=D(200), min_move=D(1), regroup=True, group_sizes=[2, 2])
    after = {i["name"]: D(i["after"]) for i in p["items"]}
    assert after == {"a1": D(315), "a3": D(315)}
    assert D(p["capacity_after"]) == 2 * 200 + 2 * 315  # sorted into groups by balance


def test_accounts_without_address_are_never_used():
    a = accs({"g1": [500, 500]})
    a[0]["address"] = None
    p = plan_withdrawal(a, D(100), floor=D(200), min_move=D(1))
    assert takes(p) == {"a2": D(100)}
    assert p["no_address"] == ["a1"]
