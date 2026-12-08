# Telegram alerts: engine log lines → messages with the group name, category filters, secrets.
from typing import Any

import pytest

from dashboard.notify import format_event
from dashboard.vault import redact

from .conftest import add_account
from .test_workers import wait_for

TOKEN = "123456789:AAH" + "x" * 32


def ev(event, message, level="info", worker="g02", account=None):
    return {
        "event": event,
        "message": message,
        "level": level,
        "worker": worker,
        "account": account,
    }


@pytest.mark.parametrize(
    ("event", "category", "needle"),
    [
        (
            ev("trade", "Trade XAUS: 8159.48 = 4079.74 + 4079.74 (1019.93 …)"),
            "trades",
            "g02</b> відкрив XAUS · $8,159",
        ),
        (
            ev("pnl", "Δ -0.32 ~ m29 -0.10 | m37 -0.22; Total P/L: -1.05"),
            "trades",
            "Δ −$0.32 · Total P/L −$1.05",
        ),
        (
            ev(
                "trade",
                "Trade XAGS: leg reached 92% of the way to liquidation, closing...",
                "warning",
            ),
            "alerts",
            "92% of the way",
        ),
        (ev("log", "Combined ROI hit 10.50%, closing..."), "alerts", "Combined ROI"),
        (
            ev("worker_crashed", "Worker exited unexpectedly (exit 1): boom", "error"),
            "errors",
            "🔴",
        ),
        (
            ev("api_error", "Cycle failed (1) ApiError: 500, retrying in 3m", "warning"),
            "errors",
            "Cycle failed",
        ),
        (ev("worker_started", "Worker started (manual), pid 42"), "workers", "▶️"),
        (
            ev(
                "emergency_close", "CLOSE_ALL finished: 27/27 verified flat", "success", worker=None
            ),
            "actions",
            "27/27",
        ),
        (ev("auth", "Login: admin from 1.2.3.4", worker=None), "security", "🔐"),
    ],
)
def test_format_event(event, category, needle):
    got = format_event(event)
    assert got is not None and got[0] == category and needle in got[1]


@pytest.mark.parametrize(
    "event",
    [
        ev(
            "worker_started", "Starting group with accounts: m29, m37"
        ),  # engine echo of dashboard start
        ev("position_opened", "Market bid 0.1 XAUS filled"),  # per-leg noise
        ev("log", "Balances: 999.00 = m29 199.00"),
        ev("api_error", "Monitoring failed: ApiError 500", "warning"),  # dashboard polling hiccup
    ],
)
def test_noise_is_not_sent(event):
    assert format_event(event) is None


@pytest.fixture
def sent(client):
    messages: list[str] = []

    async def fake_send(token, chat_id, text):
        assert token == TOKEN and chat_id == "-100123456"
        messages.append(text)

    client.app.state.svc.notifier._send = fake_send
    return messages


def configure(client, auth, **extra):
    body = {
        "token": TOKEN,
        "chat_id": "-100123456",
        "categories": ["trades", "errors"],
        "summary_hours": 0,
        **extra,
    }
    return client.put("/api/settings/telegram", json=body, headers=auth)


def test_config_validation_and_secret_handling(client, auth):
    assert (
        client.put(
            "/api/settings/telegram", json={"token": "nope", "chat_id": "-1001"}, headers=auth
        ).status_code
        == 400
    )
    assert configure(client, auth, chat_id="not a chat").status_code == 400
    assert configure(client, auth, categories=["spam"]).status_code == 400
    r = configure(client, auth)
    assert r.status_code == 200 and r.json()["configured"] is True
    for body in (r.text, client.get("/api/settings").text, client.get("/api/events").text):
        assert TOKEN not in body and "AAHxxxx" not in body
    # keep the stored token when only settings change
    assert (
        client.put(
            "/api/settings/telegram",
            json={"chat_id": "-100123456", "categories": ["trades"]},
            headers=auth,
        ).status_code
        == 200
    )
    assert (
        redact(f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        == "https://api.telegram.org/bot***tg-token***/sendMessage"
    )


def test_events_delivered_by_category(client, auth, sent):
    configure(client, auth)
    bus = client.app.state.svc.bus

    def emit(*args, **kwargs):  # events are emitted on the app's event loop, as in production
        client.portal.call(lambda: bus.emit(*args, **kwargs))

    emit("trade", "Trade XAUS: 8159.48 = 4079.74 + 4079.74", worker="g02")
    emit("worker_started", "Worker started (manual), pid 1", worker="g02")  # 'workers' disabled
    emit("worker_crashed", "Worker exited unexpectedly (exit 1): boom", level="error", worker="g03")
    wait_for(lambda: len(sent) >= 2, timeout=10)
    assert "g02</b> відкрив XAUS" in sent[0] and "g03" in sent[1]
    assert not any("pid 1" in m for m in sent)


def test_test_message_and_disable(client, auth, sent):
    assert (
        client.post("/api/settings/telegram/test", headers=auth).status_code == 400
    )  # not configured
    configure(client, auth, enabled=False)
    assert client.post("/api/settings/telegram/test", headers=auth).status_code == 200
    assert "Telegram підключено" in sent[-1]
    bus = client.app.state.svc.bus
    client.portal.call(lambda: bus.emit("trade", "Trade XAUS: 1.00 = 0.5 + 0.5", worker="g01"))
    assert len(sent) == 1  # disabled: only the explicit test went out
    r = client.put("/api/settings/telegram", json={"remove": True}, headers=auth)
    assert r.json()["configured"] is False


def test_market_closed_hold_is_an_alert():
    msg = "Market closed: holding hedged positions until it reopens at Mon 12.10 00:00 CEST, closing them then"
    assert format_event(ev("log", msg, "warning", worker="g01")) == (
        "alerts",
        f"⏸ <b>g01</b> {msg}",
    )


def test_commands_answer_only_our_chat(client, auth, sent):
    import asyncio

    configure(client, auth)
    n = client.app.state.svc.notifier
    assert set(n.commands) == {"summary", "status", "balances", "today", "refs", "take", "drop"}

    def msg(text, chat_id=-100123456):
        return {"update_id": 1, "message": {"chat": {"id": chat_id}, "text": text}}

    async def go():
        await n.handle_update(msg("/status@OmniBot"), "-100123456")
        await n.handle_update(msg("/help"), "-100123456")
        await n.handle_update(msg("/nope"), "-100123456")
        await n.handle_update(msg("hello"), "-100123456")  # not a command: no reply
        await n.handle_update(msg("/balances", chat_id=555), "-100123456")  # someone else

    asyncio.run(go())
    assert len(sent) == 3
    assert "Стан" in sent[0] and "/summary" in sent[1] and "Невідома команда /nope" in sent[2]
    events = client.get("/api/events", headers=auth).json()
    assert any("another chat 555 ignored" in e["message"] for e in events)


def test_first_poll_skips_old_commands(client, auth, sent):
    import asyncio

    configure(client, auth)
    n = client.app.state.svc.notifier
    calls = []

    async def fake_updates(token, offset):
        calls.append(offset)
        if offset == -1:
            return [{"update_id": 41, "message": {"chat": {"id": -100123456}, "text": "/summary"}}]
        raise asyncio.CancelledError  # stop the loop after the first real poll

    n._get_updates = fake_updates
    menus = []

    async def fake_menu(token, commands):
        menus.append([c["command"] for c in commands])

    n._set_commands = fake_menu
    n.db.delete_setting("telegram_update_offset")
    try:
        asyncio.run(n._commands_loop())
    except asyncio.CancelledError:
        pass
    assert calls == [-1, 42]  # the old /summary was skipped, not answered
    assert menus == [
        ["summary", "status", "balances", "today", "refs", "take", "drop", "help"]
    ]  # the "/" menu, once
    assert sent == []


def test_summary_parts_are_sent_as_separate_messages():
    from dashboard.notify import MESSAGE_BREAK, split_messages

    assert split_messages("main" + MESSAGE_BREAK + "tests") == ["main", "tests"]
    assert split_messages("only main") == ["only main"]
    assert split_messages("") == []


def test_take_command_gets_its_words_and_the_sender(client, auth, sent):
    import asyncio
    import json

    configure(client, auth)
    svc = client.app.state.svc
    acc = add_account(client, auth, 9)
    ref = {"code": "OMNIABCDEFGH", "status": "Unlocked", "used": 0, "max": 1, "own_volume": "1e6"}
    svc.db.run(
        "UPDATE account_state SET referral_json = ? WHERE account_id = ?",
        (json.dumps(ref), acc["id"]),
    )
    msg: dict[str, Any] = {
        "update_id": 1,
        "message": {"chat": {"id": -100123456}, "from": {"first_name": "Ivan"}, "text": ""},
    }

    async def go(text):
        msg["message"]["text"] = text
        await svc.notifier.handle_update(msg, "-100123456")

    asyncio.run(go("/take omniabcdefgh"))
    asyncio.run(go("/refs"))
    assert "в роботі у Ivan" in sent[0]
    assert "<s>" in sent[1] and "?ref=OMNIABCDEFGH</s> — у Ivan з" in sent[1]
    assert svc.db.get_setting("referral_claims")["OMNIABCDEFGH"]["by"] == "Ivan"
