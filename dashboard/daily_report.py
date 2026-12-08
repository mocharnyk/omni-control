# Telegram recap of each trading day (23:30 to 23:30, see stats.day_start), sent once the day is
# over and the farm is flat: every trade of the day has closed, so the figures are final. It
# waits for that up to FLAT_WAIT_SEC (a weekend crypto hold may stay open), then sends anyway.
import asyncio
import html
import re
import time
from datetime import datetime
from decimal import Decimal

from .db import Database
from .notify import TelegramNotifier
from .stats import StatsService, check_line, day_label, day_start, window_totals, worker_deltas
from .store import Store

CHECK_EVERY = 60
FLAT_WAIT_SEC = 45 * 60
SETTING = "daily_report_day"  # the last trading day reported
_SKEW = re.compile(r"P/L ([-+]?[0-9.]+)")
_TRADE = re.compile(r"Trade ([A-Z0-9]+):")


def trend_results(
    db: Database, start: float, end: float, workers: set[str] | None = None
) -> tuple[int, int, int, Decimal]:
    """Trend skew results of the trades closed in [start, end) (only these workers when given):
    count, wins, losses, sum."""
    n = wins = losses = 0
    total = Decimal(0)
    for r in db.all(
        "SELECT worker, message FROM events WHERE ts >= ? AND ts < ? "
        "AND message LIKE 'Trend skew result%'",
        (start, end),
    ):
        if workers is not None and r["worker"] not in workers:
            continue
        m = _SKEW.search(r["message"])
        if not m:
            continue
        v = Decimal(m.group(1))
        n += 1
        total += v
        wins += v > 0
        losses += v < 0
    return n, wins, losses, total


def _test_groups(store: Store) -> dict[str, dict]:
    return {g["name"]: g for g in store.list_groups() if g.get("section") == "test"}


def _trades(db: Database, start: float, end: float, workers: set[str]) -> int:
    return sum(
        1
        for r in db.all(
            "SELECT worker FROM events WHERE ts >= ? AND ts < ? AND message LIKE 'Δ %'",
            (start, end),
        )
        if r["worker"] in workers
    )


def _symbols(db: Database, start: float, end: float, worker: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in db.all(
        "SELECT worker, message FROM events WHERE ts >= ? AND ts < ? AND message LIKE 'Trade %'",
        (start, end),
    ):
        m = _TRADE.match(r["message"])
        if m and r["worker"] == worker:
            out[m.group(1)] = out.get(m.group(1), 0) + 1
    return out


def _cost(t: dict) -> tuple[float, float, float]:
    vol, burn = float(t["volume"]), float(t["burn"])
    return vol, burn, burn / vol * 10000 if vol else 0.0


def recap(db: Database, store: Store, stats: StatsService, start: float, end: float) -> str:
    """The day of the main groups; test groups get their own message (recap_tests)."""
    tests = _test_groups(store)
    groups = {k: v for k, v in stats.groups().items() if k not in tests}
    made = {g["name"]: float(g["created_at"] or 0) for g in store.list_groups()}
    accounts = [n for members in groups.values() for n in members]
    t = window_totals(stats.view, accounts, start, end)
    vol, burn, per10k = _cost(t)
    moves = float(t["move_fees"])
    trades = _trades(db, start, end, set(groups))
    label = datetime.fromisoformat(day_label(end - 1)).strftime("%d.%m")
    lines = [
        f"📅 <b>Підсумок дня {label}</b> (23:30–23:30)" + (" · основні групи" if tests else ""),
        f"Обсяг ${vol:,.0f} · витрати ${burn + moves:,.2f}"
        + (f" (угоди ${burn:,.2f} + рух коштів ${moves:,.2f})" if moves else "")
        + f" · на $10k ${per10k:.2f} · угод {trades}",
        check_line(burn, worker_deltas(db, start, stats.complete, groups, end)),
    ]
    per_group = []
    for name, members in groups.items():
        g = window_totals(stats.view, members, max(start, made.get(name, start)), end)
        if float(g["volume"]) >= 30_000:
            per_group.append((float(g["burn"]) / float(g["volume"]) * 10000, name))
    per_group.sort()
    if len(per_group) >= 2:
        best = ", ".join(f"{html.escape(n)} ${v:.2f}" for v, n in per_group[:3])
        worst = ", ".join(f"{html.escape(n)} ${v:.2f}" for v, n in per_group[::-1][:3])
        lines += [f"Найдешевші групи (на $10k): {best}", f"Найдорожчі: {worst}"]
    n, wins, losses, total = trend_results(db, start, end, set(groups))
    if n:
        lines.append(
            f"Перекос за трендом: {n} угод · у плюсі {wins} / у мінусі {losses} · "
            f"разом {'+' if total >= 0 else '-'}${abs(total):.2f}"
        )
    return "\n".join(lines)


def recap_tests(
    db: Database, store: Store, stats: StatsService, start: float, end: float
) -> str | None:
    """Separate message for the test groups: the day and the whole test so far (since the
    group's test start), so the test is compared with the main groups by cost per $10k."""
    tests = _test_groups(store)
    if not tests:
        return None
    members = stats.groups()
    main = [n for g, ms in members.items() if g not in tests for n in ms]
    _, _, main10k = _cost(window_totals(stats.view, main, start, end))
    label = datetime.fromisoformat(day_label(end - 1)).strftime("%d.%m")
    lines = [f"🧪 <b>Тестові групи {label}</b> (основні: на $10k ${main10k:.2f})"]
    for name, g in sorted(tests.items()):
        accs = members.get(name, [])
        since = float(g.get("test_since") or start)
        d_vol, d_burn, d10k = _cost(window_totals(stats.view, accs, max(start, since), end))
        a_vol, a_burn, a10k = _cost(window_totals(stats.view, accs, since, end))
        days = max(0.0, (end - since) / 86400)
        syms = _symbols(db, max(start, since), end, name)
        lines += [
            f"<b>{html.escape(name)}</b> · профіль {html.escape(str(g.get('profile') or '—'))}",
            f"День: обсяг ${d_vol:,.0f} · витрати ${d_burn:,.2f} · на $10k ${d10k:.2f} · "
            f"угод {_trades(db, max(start, since), end, {name})}",
            f"Тест ({days:.1f} дн): обсяг ${a_vol:,.0f} · витрати ${a_burn:,.2f} · "
            f"на $10k ${a10k:.2f} · угод {_trades(db, since, end, {name})}",
        ]
        if syms:
            lines.append(
                "Тікери: " + ", ".join(f"{html.escape(k)} {v}" for k, v in sorted(syms.items()))
            )
        n, wins, losses, total = trend_results(db, max(start, since), end, {name})
        if n:
            lines.append(
                f"Перекос: {n} · +{wins} / -{losses} · {'+' if total >= 0 else '-'}${abs(total):.2f}"
            )
    return "\n".join(lines)


class DailyReporter:
    def __init__(self, db: Database, store: Store, stats: StatsService, notifier: TelegramNotifier):
        self.db, self.store, self.stats, self.notifier = db, store, stats, notifier
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="daily-report")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _flat(self) -> bool:
        return not any(a["positions"] for a in self.store.list_accounts())

    async def check(self, now: float | None = None) -> bool:
        """Send the recap of the last finished trading day if it is due; True when sent."""
        now = time.time() if now is None else now
        end = day_start(now)  # the 23:30 that ended the last full day
        label = day_label(end - 1)
        done = self.db.get_setting(SETTING)
        if done is None:  # first run: start with the next day, no recap of old ones
            self.db.set_setting(SETTING, label)
            return False
        cfg = self.notifier.config()
        if done >= label or not cfg["configured"] or not cfg["enabled"]:
            return False
        if not self._flat() and now - end < FLAT_WAIT_SEC:
            return False
        await self.stats.refresh(force=True)  # every close of the day, all legs
        start = day_start(end - 1)
        text = recap(self.db, self.store, self.stats, start, end)
        tests = recap_tests(self.db, self.store, self.stats, start, end)
        self.db.set_setting(SETTING, label)
        self.notifier.enqueue(text)
        if tests:
            self.notifier.enqueue(tests)
        return True

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(CHECK_EVERY)
            try:
                await self.check()
            except Exception as e:
                self.notifier.last_error = f"daily report: {type(e).__name__}: {e}"[:200]
