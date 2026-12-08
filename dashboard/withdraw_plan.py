# "Withdraw a sum from the richest accounts" (page Ребаланс → Вивести з Omni): which account
# gives how much so that the farm keeps as much trading capacity as possible.
#
# A group's trade is sized by its poorest account, so money above the group's minimum does not
# trade ("idle"). Phase 1 takes idle money (the richest first): capacity does not change.
# Phase 2 lowers whole groups, the richest first, all to one level: each dollar then costs a
# dollar of capacity, but the groups stay even inside. Nobody goes below `floor`.
# With `regroup` (the groups are re-formed by balance right after) the current groups do not
# matter: the top balances are cut to one common level.
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any

CENT = Decimal("0.01")
MAX_TAKE = Decimal(500)  # same safety cap as every other single move


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_DOWN)


@dataclass
class Acc:
    id: int
    name: str
    group: str
    balance: Decimal
    fixed: bool = False  # left out (too small a move / no exchange address)


def _level(f, lo: Decimal, hi: Decimal, want: Decimal) -> Decimal:
    """Highest level L in [lo, hi] with f(L) >= want (f falls as L rises)."""
    for _ in range(80):
        mid = (lo + hi) / 2
        if f(mid) >= want:
            lo = mid
        else:
            hi = mid
    return lo


def capacity(balances_by_group: dict[str, list[Decimal]]) -> Decimal:
    return sum((len(b) * min(b) for b in balances_by_group.values() if b), Decimal(0))


def regrouped_capacity(balances: list[Decimal], sizes: list[int]) -> Decimal:
    """Capacity after a regroup by balance: sorted balances cut into the same group sizes."""
    ordered, out, i = sorted(balances), Decimal(0), 0
    for n in sorted(sizes):
        chunk = ordered[i : i + n]
        i += n
        if chunk:
            out += len(chunk) * min(chunk)
    return out


def _targets(accs: list[Acc], amount: Decimal, floor: Decimal, regroup: bool) -> dict[int, Decimal]:
    """Balance left on each account (before rounding / small-move filtering)."""
    free = [a for a in accs if not a.fixed]
    if regroup:
        top = max((a.balance for a in free), default=floor)

        def taken(level: Decimal) -> Decimal:
            return sum((max(Decimal(0), a.balance - max(level, floor)) for a in free), Decimal(0))

        level = _level(taken, floor, top, amount) if taken(floor) > amount else floor
        return {a.id: min(a.balance, max(level, floor)) for a in free}

    groups: dict[str, list[Acc]] = {}
    for a in accs:
        groups.setdefault(a.group, []).append(a)
    gmin = {g: min(x.balance for x in m) for g, m in groups.items()}
    base = {g: max(m, floor) for g, m in gmin.items()}  # phase 1 never goes below this

    def phase1(level: Decimal) -> Decimal:
        return sum(
            (max(Decimal(0), a.balance - max(base[a.group], level)) for a in free), Decimal(0)
        )

    top = max((a.balance for a in free), default=floor)
    idle = phase1(Decimal(0))
    if idle >= amount:
        level = _level(phase1, Decimal(0), top, amount)
        return {a.id: min(a.balance, max(base[a.group], level)) for a in free}
    # phase 2: groups whose minimum is above the floor come down together to one level
    rest = amount - idle

    def phase2(level: Decimal) -> Decimal:
        return sum((max(Decimal(0), base[a.group] - max(level, floor)) for a in free), Decimal(0))

    level = _level(phase2, floor, top, rest) if phase2(floor) > rest else floor
    return {a.id: min(a.balance, base[a.group], max(level, floor)) for a in free}


def plan_withdrawal(
    accounts: list[dict[str, Any]],
    amount: Decimal,
    *,
    floor: Decimal = Decimal(200),
    min_move: Decimal = Decimal(15),
    regroup: bool = False,
    group_sizes: list[int] | None = None,
) -> dict[str, Any]:
    """accounts: dicts with id, name, group, balance, address (exchange address or None)."""
    accs = [
        Acc(a["id"], a["name"], a["group"] or "-", Decimal(str(a["balance"] or 0)))
        for a in accounts
    ]
    no_addr = {a["id"] for a in accounts if not a.get("address")}
    for a in accs:
        a.fixed = a.id in no_addr
    target: dict[int, Decimal] = {}
    for _ in range(10):  # leave out moves below min_move, then spread their part on the rest
        target = _targets(accs, amount, floor, regroup)
        small = [
            a for a in accs if not a.fixed and Decimal(0) < a.balance - target[a.id] < min_move
        ]
        if not small:
            break
        for a in small:
            a.fixed = True
    items = []
    for a in accs:
        take = _cents(a.balance - target.get(a.id, a.balance)) if not a.fixed else Decimal(0)
        take = min(take, MAX_TAKE)
        if take >= min_move:
            items.append(
                {
                    "account_id": a.id,
                    "name": a.name,
                    "group": a.group,
                    "balance": str(a.balance),
                    "take": str(take),
                    "after": str(a.balance - take),
                }
            )
    items.sort(key=lambda i: -Decimal(i["take"]))
    # rounding down to cents leaves a few cents short: the biggest moves take them, if they can
    short = amount - sum((Decimal(i["take"]) for i in items), Decimal(0))
    for i in items:
        if short <= 0 or short >= 1:
            break
        room = min(MAX_TAKE - Decimal(i["take"]), Decimal(i["after"]) - floor)
        extra = min(short, max(Decimal(0), room))
        if extra > 0:
            i["take"] = str(Decimal(i["take"]) + extra)
            i["after"] = str(Decimal(i["after"]) - extra)
            short -= extra
    total = sum((Decimal(i["take"]) for i in items), Decimal(0))
    took = {i["account_id"]: Decimal(i["take"]) for i in items}

    def by_group(after: bool) -> dict[str, list[Decimal]]:
        out: dict[str, list[Decimal]] = {}
        for a in accs:
            out.setdefault(a.group, []).append(a.balance - (took.get(a.id, 0) if after else 0))
        return out

    before_g, after_g = by_group(False), by_group(True)
    sizes = group_sizes or [len(v) for v in before_g.values()]
    cap_before = capacity(before_g)
    cap_after = (
        regrouped_capacity([b for v in after_g.values() for b in v], sizes)
        if regroup
        else capacity(after_g)
    )
    return {
        "amount": str(amount),
        "total": str(total),
        "short": str(max(Decimal(0), amount - total)),
        "floor": str(floor),
        "min_move": str(min_move),
        "regroup": regroup,
        "items": items,
        "groups": sorted({i["group"] for i in items}),
        "balance_before": str(sum((a.balance for a in accs), Decimal(0))),
        "capacity_before": str(_cents(cap_before)),
        "capacity_after": str(_cents(cap_after)),
        "no_address": sorted(a.name for a in accs if a.id in no_addr),
    }
