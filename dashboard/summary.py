"""Short status for GET /api/summary.

No login: answered only to a client on loopback that did not come through a reverse
proxy (proxies add X-Forwarded-For). Built from memory (stats view, accounts in the
DB), never asks Omni. No addresses, no secrets."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

LOOPBACK = {"127.0.0.1", "::1"}
PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "cf-connecting-ip")


def local_direct(host: str | None, headers: Mapping[str, str]) -> bool:
    """True for a request made on the server itself straight to the port (not via Caddy)."""
    return host in LOOPBACK and not any(h in headers for h in PROXY_HEADERS)


def money(v: Decimal | float | None, places: int = 0) -> str:
    """$4.7M, $12.3K, -$48, $12.19 — fits a ~100 px cell."""
    if v is None:
        return "—"
    x = float(v)
    sign, a = ("-" if x < 0 else ""), abs(x)
    if a >= 1e6:
        body = f"{a / 1e6:.2f}M"
    elif a >= 1e4:
        body = f"{a / 1e3:.1f}K"
    else:
        body = f"{a:,.{places}f}"
    return f"{sign}${body}"


def count(v: Decimal | float) -> str:
    x = float(v)
    return f"{x / 1e6:.2f}M" if x >= 1e6 else f"{x / 1e3:.1f}K" if x >= 1e4 else f"{x:,.1f}"


def totals(week_rows: list[dict[str, Any]]) -> dict[str, Decimal]:
    """All-time volume and points, and the cost of the weeks Omni has awarded (the price per
    point uses only those, like the Stats page: the current week's cost has no points yet)."""
    vol, pts, cost = Decimal(0), Decimal(0), Decimal(0)
    awarded = {
        (r["period"], r["account"]) for r in week_rows if r["points"] and Decimal(r["points"]) > 0
    }
    for r in week_rows:
        vol += Decimal(r["volume"])
        if r["points"]:
            pts += Decimal(r["points"])
        if (r["period"], r["account"]) in awarded:
            cost += Decimal(r["burn"]) + Decimal(r["move_fees"])
    return {"volume": vol, "points": pts, "awarded_cost": cost}


def build(
    week_rows: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    active_states: tuple[str, ...],
    stats_updated_at: float | None,
    db_ok: bool,
) -> dict[str, Any]:
    t = totals(week_rows)
    running = [g for g in groups if g["status"] in active_states]
    failed = [g for g in groups if g["status"] in ("error", "orphaned")]
    balance = sum(
        (Decimal(str(a["balance"])) for a in accounts if a["balance"] is not None), Decimal(0)
    )
    rpnl = [Decimal(str(a["realized_pnl"])) for a in accounts if a["realized_pnl"] is not None]
    positions = sum(len(a["positions"]) for a in accounts)
    acc_errors = [a for a in accounts if a["last_error"]]

    if not db_ok or failed:
        status = "error"
    elif running:
        status = "running"
    elif positions:
        status = "idle"  # nothing trading but positions are still open
    else:
        status = "stopped"

    alerts: list[dict[str, str]] = []
    if not db_ok:
        alerts.append({"level": "error", "text": "База даних дашборда недоступна"})
    if failed:
        names = ", ".join(g["name"] for g in failed[:6])
        alerts.append({"level": "error", "text": f"Групи з помилкою: {names}"})
    if acc_errors:
        alerts.append(
            {"level": "warn", "text": f"Акаунтів з помилкою синхронізації: {len(acc_errors)}"}
        )
    if positions and not running:
        alerts.append(
            {"level": "warn", "text": f"Відкрито {positions} позицій, але жодна група не торгує"}
        )
    if not week_rows:
        alerts.append(
            {"level": "info", "text": "Статистика ще не завантажена (оновлюється щогодини)"}
        )

    per_point = t["awarded_cost"] / t["points"] if t["points"] > 0 else None
    headline = (
        f"Торгують {len(running)}/{len(groups)} груп · {len(accounts)} акаунтів · "
        f"баланс {money(balance)} · відкритих позицій {positions}"
    )
    return {
        "status": status,
        "headline": headline[:200],
        "metrics": [
            {"label": "Volume", "value": money(t["volume"]) if week_rows else "—"},
            {"label": "Points", "value": count(t["points"]) if t["points"] > 0 else "—"},
            {"label": "Price/point", "value": money(per_point, 2)},
            {"label": "Realized PnL", "value": money(sum(rpnl, Decimal(0))) if rpnl else "—"},
            {"label": "Balance", "value": money(balance)},
            {"label": "Groups", "value": f"{len(running)}/{len(groups)}"},
        ],
        "alerts": alerts,
        "stats_updated_at": stats_updated_at,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
