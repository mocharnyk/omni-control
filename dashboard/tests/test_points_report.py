# Weekly points report: message content, sent once per week, only when the award is complete.
from typing import Any, cast

from dashboard.db import Database
from dashboard.notify import TelegramNotifier
from dashboard.points_report import SETTING, PointsReporter, format_points_report


def row(week, account, points, cost, volume):
    return {
        "period": week,
        "account": account,
        "points": None if points is None else str(points),
        "cost": "999",  # balance cost (noisy): the report uses closed positions ("burn")
        "burn": str(cost),
        "volume": str(volume),
    }


class Stats:
    def __init__(self, rows):
        self.rows = rows

    def week_rows(self):
        return self.rows


class Notifier:
    def __init__(self, categories=("points",), configured=True):
        self.sent: list[str] = []
        self.categories = list(categories)
        self.configured = configured

    def config(self):
        return {"configured": self.configured, "enabled": True, "categories": self.categories}

    def enqueue(self, text):
        self.sent.append(text)


W43, W44 = "W43 Oct01-Oct07", "W44 Oct08-Oct14"
OLD = [row(W43, "m1", "0.4", "6", "100000"), row(W43, "m2", "0.4", "7", "160000")]


def reporter(rows, notifier=None):
    db = Database(":memory:")
    notifier = notifier or Notifier()
    return db, notifier, PointsReporter(db, cast(Any, Stats(rows)), cast(Any, notifier))


def test_format_report():
    rows = [
        row("W42 Sep24-Sep30", "m1", "0.001", "0.01", "306"),
        *OLD,
        row(W44, "m1", "1.0", "10", "200000"),
        row(W44, "m2", "0.5", "10", "150000"),
        row(W44, "m3", "0.25", "2", "50000"),
        row(W44, "m4", "0.25", "12", "100000"),
    ]
    text = format_points_report(W44, rows)
    assert "W44 Oct08-Oct14" in text
    assert "Points: <b>2.0000</b> (4 accounts)" in text
    assert "Витрачено: <b>$34.00</b>" in text
    assert "Обсяг: <b>$500.0k</b> · на $10k $0.68" in text
    assert "Ціна 1 point: <b>$17.00</b>" in text
    assert "W43      0.8000   $13.00 $260.0k  16.25" in text
    assert "W44      2.0000   $34.00 $500.0k  17.00" in text
    assert "Разом    2.8010   $47.01 $760.3k  16.78" in text
    assert "За весь час: 2.8010 points · $47.01 · <b>$16.78</b> за point" in text


def test_first_run_does_not_resend_old_weeks():
    db, notifier, rep = reporter(OLD)
    assert rep.check() == []
    assert notifier.sent == []
    assert db.get_setting(SETTING)["done"] == [W43]


def test_new_week_sent_once_when_complete():
    db, notifier, rep = reporter(OLD)
    rep.check()
    rep.stats.rows = [
        *OLD,
        row(W44, "m1", "1.0", "20", "400000"),
        row(W44, "m2", "1.2", "14", "300000"),
    ]

    assert rep.check() == [W44]
    assert rep.check() == []
    assert len(notifier.sent) == 1
    assert "W44 Oct08-Oct14" in notifier.sent[0]
    assert "За весь час: 3.0000 points · $47.00" in notifier.sent[0]


def test_partial_award_waits_one_refresh():
    db, notifier, rep = reporter(OLD)
    rep.check()
    # m2 traded but its points are not fetched yet
    rep.stats.rows = [
        *OLD,
        row(W44, "m1", "1.0", "20", "400000"),
        row(W44, "m2", None, "14", "300000"),
    ]
    assert rep.check() == []
    assert rep.check() == [W44]  # unchanged since the previous refresh: Omni gave m2 nothing


def test_partial_award_growing_is_not_sent():
    db, notifier, rep = reporter(OLD)
    rep.check()
    rep.stats.rows = [
        *OLD,
        row(W44, "m1", "1.0", "20", "400000"),
        row(W44, "m2", None, "14", "300000"),
    ]
    rep.check()
    rep.stats.rows[-1] = row(W44, "m2", "1.2", "14", "300000")
    assert rep.check() == [W44]
    assert "Points: <b>2.2000</b>" in notifier.sent[0]


def test_category_off_marks_week_without_sending():
    db, notifier, rep = reporter(OLD, Notifier(categories=["trades"]))
    rep.check()
    rep.stats.rows = [*OLD, row(W44, "m1", "1.0", "20", "400000")]
    assert rep.check() == [W44]
    assert notifier.sent == []


def test_points_category_on_for_existing_config():
    db = Database(":memory:")
    db.set_setting("telegram", {"chat_id": "-1", "categories": ["trades", "errors"]})
    n = TelegramNotifier(db, cast(Any, _Bus()))
    assert "points" in n.config()["categories"]

    db.set_setting(
        "telegram",
        {"chat_id": "-1", "categories": ["trades"], "seen_categories": ["trades", "points"]},
    )
    assert "points" not in n.config()["categories"]  # the user turned it off


class _Bus:
    def add_listener(self, _fn):
        pass


def test_report_compares_the_award_with_the_forecast():
    def spread_row(week, points, swap):
        return {
            **row(week, "m1", points, "10", "100000"),
            "spread_swap": str(swap),
            "spread_perp": "0",
        }

    rows = [
        spread_row("W44 a", "8", 100),
        spread_row("W45 b", "10", 100),
        spread_row("W46 c", "10.89", 110),
    ]
    text = format_points_report("W46 c", rows)
    # W44-W45 gave 0.08 / 0.10 points per $ of spread: 110 x 0.09 = 9.9 expected
    assert "Прогноз був: 9.9 (8.8–11.0) · факт +10 %" in text


def test_report_counts_move_fees_in_the_cost():
    rows = [*OLD, {**row(W44, "m1", "1.0", "10", "200000"), "move_fees": "0.2"}]
    text = format_points_report(W44, rows)
    assert "Витрачено: <b>$10.20</b>" in text
    assert "на $10k $0.50" in text  # trades only
