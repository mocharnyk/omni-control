# Omni market hours: indices / metals trade only inside `trading_sessions` (real shape from
# /metadata/supported_assets, 2026-10-09); crypto has no sessions and trades 24/7.
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from clients.omni import OmniClient, OmniSupportedAsset

SESSIONS = [
    {"open": "2026-10-08T22:00:00Z", "close": "2026-10-09T21:00:00Z"},  # Fri, closes 23:00 CEST
    {"open": "2026-10-11T22:00:00Z", "close": "2026-10-12T21:00:00Z"},  # Mon 00:00 CEST
    {"open": "2026-10-12T22:00:00Z", "close": "2026-10-13T21:00:00Z"},
]


def client(**asset) -> OmniClient:
    c = OmniClient.__new__(OmniClient)
    meta = {"asset": "XAGS", "has_perp": True, **asset}
    c.supported_assets = AsyncMock(return_value={"XAGS": OmniSupportedAsset(**meta)})  # type: ignore[method-assign]
    return c


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-10-09T18:43:00+00:00", True),  # Fri 20:43 CEST, inside the session
        ("2026-10-09T21:00:00+00:00", False),  # Fri 23:00 CEST, session closed (end exclusive)
        ("2026-10-10T12:00:00+00:00", False),  # Saturday
        ("2026-10-11T21:59:00+00:00", False),  # Sun 23:59 CEST, one minute before the open
        ("2026-10-11T22:00:00+00:00", True),  # Mon 00:00 CEST
        ("2026-10-12T21:30:00+00:00", False),  # daily break 23:00-00:00 CEST
        ("2026-10-20T12:00:00+00:00", False),  # beyond the published sessions: be safe
    ],
)
async def test_sessions(when, expected):
    assert await client(trading_sessions=SESSIONS).is_symbol_tradeable("XAGS", at(when)) is expected


async def test_trade_crossing_the_close_is_rejected_in_strict_mode():
    # the trade from 2026-10-09: opened 20:43 CEST for 2h27m -> would close at 23:10 CEST
    c = client(trading_sessions=SESSIONS)
    open_at = at("2026-10-09T18:43:00+00:00")
    close_at = open_at + timedelta(hours=2, minutes=27)
    assert await c.is_symbol_tradeable("XAGS", open_at)
    assert not await c.is_symbol_tradeable("XAGS", close_at)


async def test_closing_is_also_refused_outside_sessions():
    c = client(trading_sessions=SESSIONS)
    assert not await c.is_symbol_tradeable(
        "XAGS", at("2026-10-10T12:00:00+00:00"), reduce_only=True
    )


async def test_no_sessions_means_24_7():
    c = client()
    assert await c.is_symbol_tradeable("XAGS", at("2026-10-10T12:00:00+00:00"))


async def test_close_only_mode_still_applies():
    c = client(trading_sessions=SESSIONS, is_close_only_mode=True)
    when = at("2026-10-09T18:43:00+00:00")
    assert not await c.is_symbol_tradeable("XAGS", when)
    assert await c.is_symbol_tradeable("XAGS", when, reduce_only=True)


async def test_unknown_or_spot_only_symbol():
    c = client(has_perp=False, trading_sessions=SESSIONS)
    assert not await c.is_symbol_tradeable("XAGS", at("2026-10-09T18:43:00+00:00"))
    assert not await c.is_symbol_tradeable("NOPE", at("2026-10-09T18:43:00+00:00"))


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("2026-10-09T23:56:00+00:00", "2026-10-11T22:00:00+00:00"),  # Sat 01:56 CEST -> Mon 00:00
        ("2026-10-12T21:30:00+00:00", "2026-10-12T22:00:00+00:00"),  # daily break -> 00:00
        ("2026-10-09T18:43:00+00:00", None),  # open now
        ("2026-10-20T12:00:00+00:00", None),  # nothing published after it
    ],
)
async def test_next_market_open(when, expected):
    got = await client(trading_sessions=SESSIONS).next_market_open("XAGS", at(when))
    assert got == (at(expected) if expected else None)


async def test_next_market_open_without_schedule():
    assert await client().next_market_open("XAGS", at("2026-10-10T12:00:00+00:00")) is None
