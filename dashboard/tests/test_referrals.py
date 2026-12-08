# Telegram /refs: share links of the accounts with a free invite.
from dashboard.notify import split_messages
from dashboard.referrals import refs_message


def acc(name, code=None, used=None, max_=None, volume=None, status="Unlocked"):
    ref = {"code": code, "status": status, "used": used, "max": max_, "own_volume": volume}
    return {"name": name, "referral": ref}


def test_refs_lists_free_invites_with_links_then_used_and_locked():
    text = refs_message(
        [
            acc("m54", "OMNI8RJRZBJ2", 0, 1, "1010000"),
            acc("m69", "OMNIF63U1TX0", 1, 2, "2470000"),
            acc("m70", "OMNIFULL0000", 1, 1, "2290000"),
            acc("m44", status="Locked", volume="938000"),
            acc("m29", status="Locked", volume="700000"),
            {"name": "new", "referral": None},
        ]
    )
    lines = text.splitlines()
    assert "вільних 2 ·" in lines[0]
    assert lines[1].startswith("<b>m54</b> · 1 з 1 · https://omni.variational.io/?ref=OMNI8RJRZBJ2")
    assert "https://omni.variational.io/?ref=OMNIF63U1TX0" in lines[2]
    assert "m70 <code>OMNIFULL0000</code>" in text and "?ref=OMNIFULL0000" not in text
    assert (
        "Ще закриті (код відкривається на $1M обсягу): 2. Найближчі: m44 $0.94M, m29 $0.70M" in text
    )


def test_refs_before_the_first_sync_and_long_lists_split():
    assert "ще не підтягнулись" in refs_message([{"name": "m1", "referral": None}])
    many = [acc(f"m{i:02}", f"OMNI{i:08}", 0, 1, "1000000") for i in range(60)]
    parts = split_messages(refs_message(many))
    assert len(parts) == 3 and all(len(p) < 4096 for p in parts)


def test_take_strikes_the_code_for_the_other_one():
    from dashboard.referrals import drop, take

    accounts = [acc("m54", "OMNI8RJRZBJ2", 0, 1, "1010000"), acc("m70", "OMNI2FREE000", 1, 3)]
    claims, reply = take(accounts, {}, ["m54"], "Ivan", 1_795_740_000)
    assert "в роботі у Ivan" in reply and "?ref=OMNI8RJRZBJ2" in reply
    lines = refs_message(accounts, claims).splitlines()
    assert "вільних 1, в роботі 1" in lines[0]
    assert lines[1].startswith("<b>m70</b>")  # the free one first
    assert lines[2].startswith(
        "<s><b>m54</b> · 1 з 1 · https://omni.variational.io/?ref=OMNI8RJRZBJ2</s> — у Ivan з "
    )
    # the partner cannot take it, Ivan taking it again is fine
    claims, reply = take(accounts, claims, ["omni8rjrzbj2"], "Partner", 1_795_740_100)
    assert "уже в роботі у Ivan" in reply
    assert "✅" in take(accounts, claims, ["m54"], "Ivan", 1_795_740_200)[1]
    # someone used it from Twitter but m70 has more invites: still in work
    claims, _ = take(accounts, claims, ["M70"], "Partner", 1_795_740_300)
    accounts[1]["referral"]["used"] = 2
    assert "<s><b>m70</b> · 1 з 3" in refs_message(accounts, claims)
    # given back
    claims, reply = drop(accounts, claims, ["m70"])
    assert "знову вільна" in reply and "OMNI2FREE000" not in claims
    # every invite of m54 used: the mark goes, the code moves to the used-up ones
    accounts[0]["referral"]["used"] = 1
    text = refs_message(accounts, claims)
    assert "<s>" not in text and "Усі запрошення використані: m54" in text


def test_take_unknown_used_up_and_no_args():
    from dashboard.referrals import take

    accounts = [acc("m54", "OMNI8RJRZBJ2", 0, 1), acc("m70", "OMNIFULL0000", 1, 1)]
    assert "Не знайшов" in take(accounts, {}, ["m99"], "x", 1.0)[1]
    assert "/take m54" in take(accounts, {}, [], "x", 1.0)[1]
    assert "вже використані" in take(accounts, {}, ["m70"], "x", 1.0)[1]
