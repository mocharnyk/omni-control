# Telegram report when Omni awards the weekly points: points, cost, volume and price per point for
# the new week and every awarded week before it, and the week's points forecast against the award.
# Numbers are the Stats page's week rows.
# Per group / per account prices are left out on purpose: groups are regrouped between weeks and a
# single hedge leg always wins or loses, so those prices are noise (e.g. −100 $/point).
import html
from collections import defaultdict
from decimal import Decimal
from typing import Any

from .db import Database
from .notify import TelegramNotifier
from .stats import StatsService, points_forecast

SETTING = "points_reported"


def _d(value: Any) -> Decimal:
    return Decimal(str(value)) if value not in (None, "") else Decimal(0)


def _cost(row: dict[str, Any]) -> Decimal:
    # everything spent, as the Stats page: closed positions + deposit / withdrawal fees
    return _d(row["burn"]) + _d(row.get("move_fees"))


def forecast_line(week: str, rows: list[dict[str, Any]], points: Decimal) -> str | None:
    """«Прогноз був: X (lo–hi) · факт ±N %»: what the week's spread should have earned (from the
    weeks before it) against what Omni awarded."""
    fc = [f for f in points_forecast(rows) if f["period"] == week]
    expected = sum((_d(f["expected"]) for f in fc), Decimal(0))
    if expected <= 0:
        return None
    lo = sum((_d(f["lo"]) for f in fc), Decimal(0))
    hi = sum((_d(f["hi"]) for f in fc), Decimal(0))
    dev = (points / expected - 1) * 100
    return f"Прогноз був: {expected:.1f} ({lo:.1f}–{hi:.1f}) · факт {dev:+.0f} %"


def _money(v: Decimal) -> str:
    return f"-${-v:,.2f}" if v < 0 else f"${v:,.2f}"


def _vol(v: Decimal) -> str:
    return f"${v / 1000:,.1f}k" if v >= 1000 else f"${v:,.0f}"


def _price(cost: Decimal, points: Decimal) -> str:
    return f"${cost / points:,.2f}" if points > 0 else "—"


def week_totals(rows: list[dict[str, Any]]) -> dict[str, dict[str, Decimal]]:
    """{week: points, cost, volume, accounts (with points)} for weeks Omni has awarded."""
    out: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {
            "points": Decimal(0),
            "cost": Decimal(0),
            "burn": Decimal(0),
            "volume": Decimal(0),
            "accounts": Decimal(0),
        }
    )
    for r in rows:
        w = out[r["period"]]
        w["points"] += _d(r["points"])
        w["cost"] += _cost(r)
        w["burn"] += _d(r["burn"])  # trades only: the cost per $10k, as on the Stats page
        w["volume"] += _d(r["volume"])
        w["accounts"] += 1 if _d(r["points"]) > 0 else 0
    return {k: v for k, v in sorted(out.items()) if v["points"] > 0}


def format_points_report(week: str, rows: list[dict[str, Any]]) -> str:
    """HTML message for the newly awarded `week`. rows: Stats week rows of all weeks."""
    weeks = week_totals(rows)
    cur = weeks[week]
    per10k = cur["burn"] / cur["volume"] * 10000 if cur["volume"] else Decimal(0)

    table = [f"{'Тиждень':<7} {'Points':>7} {'Витрати':>8} {'Обсяг':>7} {'$/pt':>6}"]
    total = {"points": Decimal(0), "cost": Decimal(0), "volume": Decimal(0)}
    for name, w in weeks.items():
        price = _price(w["cost"], w["points"]).lstrip("$")
        table.append(
            f"{name.split()[0]:<7} {w['points']:>7.4f} {_money(w['cost']):>8} "
            f"{_vol(w['volume']):>7} {price:>6}"
        )
        for k in total:
            total[k] += w[k]
    table.append(
        f"{'Разом':<7} {total['points']:>7.4f} {_money(total['cost']):>8} "
        f"{_vol(total['volume']):>7} {_price(total['cost'], total['points']).lstrip('$'):>6}"
    )

    forecast = forecast_line(week, rows, cur["points"])
    return "\n".join(
        [
            f"🎯 <b>Omni нарахував points</b> · {html.escape(week)}",
            "",
            f"Points: <b>{cur['points']:.4f}</b> ({cur['accounts']} accounts)",
            *([forecast] if forecast else []),
            f"Витрачено: <b>{_money(cur['cost'])}</b>",
            f"Обсяг: <b>{_vol(cur['volume'])}</b> · на $10k {_money(per10k)}",
            f"Ціна 1 point: <b>{_price(cur['cost'], cur['points'])}</b>",
            "",
            "<pre>" + html.escape("\n".join(table)) + "</pre>",
            f"За весь час: {total['points']:.4f} points · {_money(total['cost'])} · "
            f"<b>{_price(total['cost'], total['points'])}</b> за point",
        ]
    )


class PointsReporter:
    """Sends one report per week, once Omni has awarded it. A week counts as awarded when every
    account that traded in it has points, or when its total did not change since the previous
    refresh (Omni may award zero to an account, and points are fetched account by account)."""

    def __init__(self, db: Database, stats: StatsService, notifier: TelegramNotifier):
        self.db = db
        self.stats = stats
        self.notifier = notifier

    def check(self) -> list[str]:
        rows = self.stats.week_rows()
        awarded = {w: t["points"] for w, t in week_totals(rows).items()}

        state = self.db.get_setting(SETTING)
        if state is None:  # first run: weeks awarded before this feature are not re-sent
            self.db.set_setting(SETTING, {"done": sorted(awarded), "pending": {}})
            return []

        done, pending = set(state.get("done", [])), dict(state.get("pending", {}))
        sent: list[str] = []
        for week in sorted(awarded):
            if week in done:
                continue
            week_rows = [r for r in rows if r["period"] == week]
            traded = {r["account"] for r in week_rows if _d(r["volume"]) > 0}
            got = {r["account"] for r in week_rows if _d(r["points"]) > 0}
            if not (traded <= got or pending.get(week) == str(awarded[week])):
                pending[week] = str(awarded[week])
                continue
            self._send(week, rows)
            done.add(week)
            pending.pop(week, None)
            sent.append(week)
        self.db.set_setting(SETTING, {"done": sorted(done), "pending": pending})
        return sent

    def _send(self, week: str, rows: list[dict[str, Any]]) -> None:
        cfg = self.notifier.config()
        if cfg["configured"] and cfg["enabled"] and "points" in cfg["categories"]:
            self.notifier.enqueue(format_points_report(week, rows))
