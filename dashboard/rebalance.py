# Rebalance (operator-initiated): accounts above the target send their surplus to their own
# exchange deposit address (Bitget / MEXC), the exchanges then fund the accounts below it.
# Stage 1: exchange addresses per account and the plan (read-only). Moving money comes later.
import re
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any

from .exchanges import EXCHANGES as API_EXCHANGES
from .store import Store, StoreError

# exchanges the dashboard has API clients for (distribution pays from them); binance: address only
EXCHANGES = (*API_EXCHANGES, "binance")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
CENT = Decimal("0.01")
DEFAULT_THRESHOLD = Decimal(15)  # smaller moves are not worth the withdrawal fees
FEE_RESERVE = Decimal(1)  # per receiving account: exchange withdrawal fee on Arbitrum


@dataclass
class AddressRow:
    line: int
    account: str
    exchange: str
    address: str
    error: str | None = None


def parse_addresses(store: Store, text: str) -> list[AddressRow]:
    """Lines `account, exchange, address` (comma, semicolon, tab or spaces)."""
    names = {a["name"].lower(): a["name"] for a in store.list_accounts()}
    # 1 account = 1 exchange address: an address already bound to another account is refused
    bound = {
        r["cex_addr"].lower(): r["name"]
        for r in store.db.all("SELECT name, cex_addr FROM accounts WHERE cex_addr IS NOT NULL")
    }
    rows: list[AddressRow] = []
    seen: set[str] = set()
    seen_addr: dict[str, str] = {}
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"[,;\t ]+", line) if p]
        if len(parts) != 3:
            rows.append(AddressRow(i, "", "", "", "очікується: account, біржа, адреса"))
            continue
        account, exchange, address = parts[0], parts[1].lower(), parts[2]
        row = AddressRow(i, names.get(account.lower(), account), exchange, address)
        if account.lower() not in names:
            row.error = "такого account немає"
        elif exchange not in EXCHANGES:
            row.error = "біржа: " + ", ".join(EXCHANGES)
        elif not ADDRESS_RE.match(address):
            row.error = "адреса має бути 0x + 40 hex (USDC, мережа Arbitrum)"
        elif row.account.lower() in seen:
            row.error = "account повторюється"
        elif address.lower() in seen_addr:
            row.error = f"адреса вже вказана для {seen_addr[address.lower()]} у цьому списку"
        elif bound.get(address.lower(), row.account) != row.account:
            row.error = f"адреса вже прив'язана до {bound[address.lower()]}"
        seen.add(row.account.lower())
        seen_addr.setdefault(address.lower(), row.account)
        rows.append(row)
    return rows


def save_addresses(store: Store, rows: list[AddressRow]) -> int:
    if not rows:
        raise StoreError("Порожній список")
    bad = [r for r in rows if r.error]
    if bad:
        raise StoreError(
            f"Помилки у {len(bad)} рядках, нічого не збережено: "
            + "; ".join(f"рядок {r.line}: {r.error}" for r in bad[:5])
        )
    ids = {a["name"]: a["id"] for a in store.list_accounts()}
    with store.db.tx() as conn:
        for r in rows:
            conn.execute(
                "UPDATE accounts SET cex_name = ?, cex_addr = ? WHERE id = ?",
                (r.exchange, r.address, ids[r.account]),
            )
    return len(rows)


@dataclass
class PlanItem:
    account_id: int
    name: str
    group: str | None
    balance: Decimal
    target: Decimal
    send: Decimal = Decimal(0)
    receive: Decimal = Decimal(0)
    need: Decimal = Decimal(0)  # below target (>= threshold): what distribution tops up
    exchange: str | None = None  # where the surplus goes / where the top-up comes from
    issues: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "name": self.name,
            "group": self.group,
            "balance": str(self.balance),
            "target": str(self.target),
            "send": str(self.send),
            "receive": str(self.receive),
            "need": str(self.need),
            "exchange": self.exchange,
            "issues": self.issues,
        }


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_DOWN)


def plan(
    store: Store,
    *,
    mode: str = "avg",
    minimum: Decimal | None = None,
    threshold: Decimal = DEFAULT_THRESHOLD,
    extra_funds: Decimal = Decimal(0),
    group_id: int | None = None,
) -> dict[str, Any]:
    """avg: everyone towards the average. min: lift accounts below `minimum`, taking from the
    richest down to the average. Moves under `threshold` are skipped.
    group_id: only that group's accounts, levelled to their own average (money on the exchanges
    still pays the top-ups but does not raise the group's target)."""
    if mode not in ("avg", "min"):
        raise StoreError("Режим: avg або min")
    if mode == "min" and (minimum is None or minimum <= 0):
        raise StoreError("Вкажіть мінімальний баланс")
    accounts = [a for a in store.list_accounts() if a["enabled"] and a["balance"] is not None]
    if group_id is not None:
        accounts = [a for a in accounts if a["group_id"] == group_id]
    if len(accounts) < 2:
        raise StoreError("Замало accounts з відомим балансом")
    addr = {
        r["id"]: (r["cex_name"], r["cex_addr"])
        for r in store.db.all("SELECT id, cex_name, cex_addr FROM accounts")
    }
    balances = {a["id"]: Decimal(str(a["balance"])) for a in accounts}
    # extra_funds: money already collected on the exchanges, part of the farm's capital
    in_average = extra_funds if group_id is None else Decimal(0)
    avg = _cents((sum(balances.values()) + in_average) / len(balances))
    target = avg if mode == "avg" else max(minimum or Decimal(0), Decimal(0))

    items = {
        a["id"]: PlanItem(a["id"], a["name"], a.get("group_name"), balances[a["id"]], target)
        for a in accounts
    }
    for a in accounts:
        if a.get("worker_status") in ("running", "starting", "stopping", "backoff"):
            items[a["id"]].issues.append(
                "група працює: «Зібрати» лише після STOP (роздача — можна)"
            )

    # who needs money
    need = {i: target - it.balance for i, it in items.items() if target - it.balance >= threshold}
    for i, v in need.items():
        items[i].need = _cents(v)
    # who can give: above the average (both modes never take an account below the average)
    floor = avg if mode == "min" else target
    give = {i: it.balance - floor for i, it in items.items() if it.balance - floor >= threshold}
    for i in give:
        items[i].target = floor

    fees = FEE_RESERVE * len(need)
    available = sum(give.values(), Decimal(0))
    wanted = sum(need.values(), Decimal(0))
    # scale the side that is larger so both match (fees come out of what was collected)
    if wanted + fees > available and wanted > 0:
        k = max(available - fees, Decimal(0)) / wanted
        need = {i: _cents(v * k) for i, v in need.items()}
        need = {i: v for i, v in need.items() if v >= threshold}
    elif available > wanted + fees and available > 0:
        k = (wanted + fees) / available
        give = {i: _cents(v * k) for i, v in give.items()}
        give = {i: v for i, v in give.items() if v >= threshold}

    collected: dict[str, Decimal] = {e: Decimal(0) for e in EXCHANGES}
    for i, v in give.items():
        it = items[i]
        it.send = _cents(v)
        cex, address = addr.get(i, (None, None))
        if not cex or not address:
            it.issues.append("немає адреси біржі: надлишок нікуди відправити")
            it.send = Decimal(0)
            continue
        it.exchange = cex
        collected[cex] += it.send

    # money already on the exchanges: "distribute" hands it out to everyone below the target,
    # scaled down when it does not cover all of it (same rule as the run, without the spread)
    if extra_funds > 0 and need:
        wanted = sum((items[i].need for i in need), Decimal(0))
        usable = extra_funds - FEE_RESERVE * len(need)
        k = min(Decimal(1), max(usable, Decimal(0)) / wanted) if wanted > 0 else Decimal(0)
        for i in need:
            items[i].receive = _cents(items[i].need * k)
            if items[i].receive < items[i].need:
                items[i].issues.append(f"на біржах замало: {int(k * 100)} % нестачі")
        need = {}
    # receivers are funded by the exchange that collected the most first
    pools = {e: v for e, v in collected.items() if e in API_EXCHANGES}
    for i, v in sorted(need.items(), key=lambda kv: -kv[1]):
        it = items[i]
        amount = _cents(v)
        source = max(pools, key=lambda e: pools[e])
        if pools[source] < amount + FEE_RESERVE:
            amount = _cents(pools[source] - FEE_RESERVE)
        if amount < threshold:
            it.issues.append("не вистачило зібраних коштів")
            continue
        it.receive = amount
        it.exchange = source
        pools[source] -= amount + FEE_RESERVE

    rows = sorted(items.values(), key=lambda it: (-(it.send or 0), it.receive, it.name))
    senders = [it for it in rows if it.send > 0]
    receivers = [it for it in rows if it.receive > 0]
    return {
        "mode": mode,
        "group_id": group_id,
        "exchange_funds": str(extra_funds),
        "average": str(avg),
        "target": str(target),
        "threshold": str(threshold),
        "fee_reserve": str(FEE_RESERVE),
        "items": [it.as_json() for it in rows],
        "summary": {
            "senders": len(senders),
            "receivers": len(receivers),
            "send_total": str(sum((it.send for it in senders), Decimal(0))),
            "receive_total": str(sum((it.receive for it in receivers), Decimal(0))),
            "per_exchange": {
                e: {
                    "in": str(collected[e]),
                    "out": str(
                        sum((it.receive for it in receivers if it.exchange == e), Decimal(0))
                    ),
                }
                for e in EXCHANGES
            },
            "without_address": [it.name for it in rows if "немає адреси" in " ".join(it.issues)],
            "groups_running": sorted(
                {it.group or "-" for it in rows if any("група працює" in x for x in it.issues)}
            ),
        },
    }
