# Re-form groups from their enabled accounts: even sizes (2..max), by balance or at random.
# All groups, or only the chosen ones (the rest keep trading): only those must be stopped and
# without open positions; the new groups reuse the chosen names. Nothing is started.
import math
import random
from typing import Any

from .events import EventBus
from .store import ACTIVE_WORKER_STATES, Store, StoreError, validate_name


def even_sizes(n: int, max_size: int) -> list[int]:
    """Split n into the fewest groups of at most max_size with sizes differing by at most 1."""
    if not 2 <= max_size <= 5:
        raise StoreError("Розмір групи: від 2 до 5")
    if n < 2:
        raise StoreError("Потрібно щонайменше 2 enabled accounts")
    count = math.ceil(n / max_size)
    base, extra = divmod(n, count)
    sizes = [base + 1] * extra + [base] * (count - extra)
    if min(sizes) < 2:
        raise StoreError(
            f"{n} accounts не ділиться на групи по 2–{max_size} — оберіть інший розмір"
        )
    return sizes


class Regrouper:
    def __init__(self, store: Store, bus: EventBus):
        self.store = store
        self.bus = bus

    def _blockers(
        self, accounts: list[dict[str, Any]], group_ids: set[int] | None = None
    ) -> list[str]:
        problems = []
        running = [
            g["name"]
            for g in self.store.list_groups()
            if g["status"] in ACTIVE_WORKER_STATES and (group_ids is None or g["id"] in group_ids)
        ]
        if running:
            problems.append(f"працюють групи: {', '.join(running)} — спочатку STOP")
        with_pos = [a["name"] for a in accounts if a["positions"]]
        if with_pos:
            problems.append(f"відкриті позиції: {', '.join(with_pos)} — спочатку CLOSE")
        return problems

    def plan(
        self,
        *,
        max_size: int,
        method: str,
        prefix: str,
        profile: str | None,
        seed: int | None,
        group_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        if method not in ("balance", "random"):
            raise StoreError("Спосіб: balance або random")
        prefix = validate_name(prefix or "g", "Префікс груп")
        version = self.store.current_version()
        profile = profile or version["default"]
        if profile not in version["profiles"]:
            raise StoreError(f"Профіль «{profile}» не існує")
        all_groups = self.store.list_groups()
        test_ids = {g["id"] for g in all_groups if g["section"] == "test"}
        chosen = None
        if group_ids:
            chosen = {g["id"] for g in all_groups if g["id"] in set(group_ids)}
            if len(chosen) != len(set(group_ids)):
                raise StoreError("Деяких груп не існує")
        # "all groups" = the main section: accounts in strategy-test groups are never mixed in
        all_accounts = [
            a
            for a in self.store.list_accounts()
            if (a["group_id"] in chosen if chosen is not None else a["group_id"] not in test_ids)
        ]
        accounts = [a for a in all_accounts if a["enabled"]]
        sizes = even_sizes(len(accounts), max_size)
        seed = seed if seed is not None else random.randrange(1, 2**31)
        if method == "balance":
            ordered = sorted(accounts, key=lambda a: (float(a["balance"] or 0), a["name"]))
        else:
            ordered = sorted(accounts, key=lambda a: a["name"])
            random.Random(seed).shuffle(ordered)
        names = self._names(all_groups, chosen, len(sizes), prefix)
        groups, start = [], 0
        for i, size in enumerate(sizes):
            chunk = ordered[start : start + size]
            start += size
            balances = [float(a["balance"]) for a in chunk if a["balance"] is not None]
            groups.append(
                {
                    "name": names[i],
                    "accounts": [
                        {"id": a["id"], "name": a["name"], "balance": a["balance"]} for a in chunk
                    ],
                    "min_balance": min(balances) if balances else None,
                }
            )
        return {
            "groups": groups,
            "method": method,
            "seed": seed,
            "profile": profile,
            "max_size": max_size,
            "prefix": prefix,
            "accounts": len(accounts),
            "disabled": [a["name"] for a in all_accounts if not a["enabled"]],
            "replaces": [
                g["name"]
                for g in all_groups
                if (g["id"] in chosen if chosen is not None else g["id"] not in test_ids)
            ],
            "keeps": [
                g["name"]
                for g in all_groups
                if (g["id"] not in chosen if chosen is not None else g["id"] in test_ids)
            ],
            "group_ids": sorted(chosen) if chosen is not None else None,
            "blockers": self._blockers(
                accounts, chosen if chosen is not None else {g["id"] for g in all_groups} - test_ids
            ),
        }

    @staticmethod
    def _names(
        all_groups: list[dict[str, Any]], chosen: set[int] | None, count: int, prefix: str
    ) -> list[str]:
        """All groups: prefix01.. . Chosen ones: their own names first (sorted), then the next
        free prefixNN, so the groups that keep trading are never renamed."""
        if chosen is None:  # all main groups: renumber, skipping names the test groups use
            chosen = {g["id"] for g in all_groups if g["section"] != "test"}
            own = []
        else:
            own = sorted(g["name"] for g in all_groups if g["id"] in chosen)
        taken = {g["name"] for g in all_groups if g["id"] not in chosen}
        names, i = own[:count], 1
        while len(names) < count:
            name = f"{prefix}{i:02d}"
            if name not in taken and name not in names:
                names.append(name)
            i += 1
        return names

    def apply(
        self,
        *,
        max_size: int,
        method: str,
        prefix: str,
        profile: str | None,
        seed: int,
        author: str,
        group_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        plan = self.plan(
            max_size=max_size,
            method=method,
            prefix=prefix,
            profile=profile,
            seed=seed,
            group_ids=group_ids,
        )
        if plan["blockers"]:
            raise StoreError("Перегрупування неможливе: " + "; ".join(plan["blockers"]), status=409)
        chosen = plan["group_ids"]
        replaced = set(plan["replaces"])
        for g in self.store.list_groups():
            if g["name"] in replaced:
                self.store.delete_group(g["id"])
        if chosen is None:  # also accounts that were in no group (delete_group frees the rest)
            self.store.db.run(
                "UPDATE accounts SET group_id = NULL, position = 0 WHERE group_id IS NULL"
            )
        for g in plan["groups"]:
            gid = self.store.create_group(g["name"])
            self.store.set_members(gid, [a["id"] for a in g["accounts"]])
            self.store.db.run("UPDATE groups SET profile = ? WHERE id = ?", (plan["profile"], gid))
        scope = "" if chosen is None else f" (only {', '.join(plan['replaces'])})"
        self.bus.emit(
            "config_changed",
            f"Regrouped {plan['accounts']} accounts into {len(plan['groups'])} groups{scope} "
            f"({'by balance' if method == 'balance' else 'random'}, max {max_size}, "
            f"profile «{plan['profile']}») by {author}",
            level="warning",
        )
        self.bus.notify("groups")
        self.bus.notify("accounts")
        return plan
