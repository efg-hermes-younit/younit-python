"""Today's candles from the trade tape: younit.trade_tape, Client.today_candles, the MCP tool."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

import younit.client as client_module
from younit import trade_tape
from younit.client import Client
from younit.mcp_server import server as mcp_server
from younit.models.streaming import Subscription, TradeUpdate

CAIRO = ZoneInfo("Africa/Cairo")
WINTER = date(2026, 11, 26)  # Cairo is UTC+2
SUMMER = date(2026, 7, 1)  # Cairo is UTC+3


def trade(
    key: str, hhmmss: str, price: float | None, volume: int = 100, command: str = "ADD"
) -> dict[str, str | None]:
    return {
        "command": command,
        "key": key,
        "m_TicketNumber": key,
        "m_TradePrice": None if price is None else str(price),
        "m_TradeVolume": str(volume),
        "m_LastUpdated": hhmmss,
    }


# Received out of order, with a repeat, a DELETE and rows without price or time.
# In Cairo winter time: 10:00:05 @5.10, 10:00:40 @5.05, 10:03:00 @5.20,
# 10:07:30 @5.30, 10:16:00 @5.25.
EVENTS = [
    trade("4", "080730", 5.30, 400),
    trade("2", "080040", 5.05, 200),
    trade("1", "080005", 5.10, 100),
    trade("5", "081600", 5.25, 500),
    trade("3", "080300", 5.20, 300),
    trade("2", "080040", 5.05, 200),  # repeated
    trade("6", "080100", 9.99, 999),
    trade("6", "080100", 9.99, 999, command="DELETE"),
    trade("7", "080200", None),  # no price
    trade("8", "", 5.00),  # no time
]


def timed(events: list[dict[str, str | None]], day: date = WINTER) -> list[Any]:
    return trade_tape.timed_trades([TradeUpdate(raw) for raw in events], day)


class TestTradeTape:
    def test_dedupes_drops_deleted_and_incomplete_rows_and_sorts_by_time(self) -> None:
        trades = timed(EVENTS)
        assert [t.key for _, t in trades] == ["1", "2", "3", "4", "5"]
        assert [when.time() for when, _ in trades] == [
            time(10, 0, 5),
            time(10, 0, 40),
            time(10, 3),
            time(10, 7, 30),
            time(10, 16),
        ]

    def test_same_second_sorts_by_ticket_number(self) -> None:
        trades = timed([trade("10", "080000", 5.0), trade("9", "080000", 5.1)])
        assert [t.ticket_number for _, t in trades] == ["9", "10"]

    @pytest.mark.parametrize(("day", "utc"), [(WINTER, "080000"), (SUMMER, "070000")])
    def test_utc_time_becomes_cairo_time_on_that_day(self, day: date, utc: str) -> None:
        when = trade_tape.trade_time(utc, day)
        assert when == datetime(day.year, day.month, day.day, 10, 0, tzinfo=CAIRO)
        assert when is not None and when.tzinfo is not None

    def test_one_minute_candles(self) -> None:
        candles = trade_tape.build_candles(timed(EVENTS), 1)
        assert [(c.timestamp.time() if c.timestamp else None) for c in candles] == [
            time(10, 0),
            time(10, 3),
            time(10, 7),
            time(10, 16),
        ]
        first = candles[0]
        assert (first.open, first.high, first.low, first.close, first.volume) == (
            5.10,
            5.10,
            5.05,
            5.05,
            300.0,
        )
        assert first.timestamp == datetime(2026, 11, 26, 10, 0, tzinfo=CAIRO)

    def test_five_minute_candles(self) -> None:
        candles = trade_tape.build_candles(timed(EVENTS), 5)
        assert [(c.timestamp.time() if c.timestamp else None) for c in candles] == [
            time(10, 0),
            time(10, 5),
            time(10, 15),
        ]
        assert (candles[0].open, candles[0].high, candles[0].close, candles[0].volume) == (
            5.10,
            5.20,
            5.20,
            600.0,
        )

    def test_fifteen_minute_candles(self) -> None:
        candles = trade_tape.build_candles(timed(EVENTS), 15)
        assert len(candles) == 2
        c = candles[0]
        assert (c.open, c.high, c.low, c.close, c.volume) == (5.10, 5.30, 5.05, 5.30, 1000.0)
        assert candles[1].timestamp == datetime(2026, 11, 26, 10, 15, tzinfo=CAIRO)

    def test_open_is_the_first_trade_by_time_not_first_received(self) -> None:
        candles = trade_tape.build_candles(timed(EVENTS), 60)
        assert EVENTS[0]["m_TradePrice"] == "5.3"  # received first
        assert candles[0].open == 5.10

    def test_no_trades_gives_no_candles(self) -> None:
        assert trade_tape.build_candles(timed([]), 1) == []

    @pytest.mark.parametrize("minutes", [0, -5, 7, 45, 90, 300, True, 1.5])
    def test_invalid_candle_sizes_are_refused(self, minutes: Any) -> None:
        with pytest.raises(ValueError, match="minutes must divide 60"):
            trade_tape.validate_minutes(minutes)

    @pytest.mark.parametrize("minutes", [1, 5, 15, 30, 60, 120, 240])
    def test_valid_candle_sizes(self, minutes: int) -> None:
        assert trade_tape.validate_minutes(minutes) == minutes


class FakeTradeStream:
    """Replays a list of raw trade events on subscribe, like the server does."""

    def __init__(self, events: list[dict[str, str | None]]) -> None:
        self.events = events
        self.subscribed: list[int] = []
        self.unsubscribed: list[Subscription] = []

    def is_connected(self) -> bool:
        return True

    def connect(self, timeout: float | None = None) -> None:
        pass

    def _subscribe_trades_id(self, stock_id: int, on_update: Any, on_error: Any = None) -> Any:
        self.subscribed.append(stock_id)
        for raw in self.events:
            on_update(TradeUpdate(raw))
        return Subscription(stream_type="SecurityTrades", item=f"ts{stock_id}", on_update=print)

    def unsubscribe(self, subscription: Subscription) -> None:
        self.unsubscribed.append(subscription)


@pytest.fixture
def fast_tape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_TAPE_QUIET_SECONDS", 0.05)
    monkeypatch.setattr(client_module, "_TAPE_FIRST_TRADE_WAIT", 0.05)


def bare_client(events: list[dict[str, str | None]]) -> Client:
    client = Client.__new__(Client)
    client._resolve = MagicMock(return_value=(1, 649))  # type: ignore[method-assign]
    client.streaming = FakeTradeStream(events)  # type: ignore[assignment]
    return client


@pytest.mark.usefixtures("fast_tape")
class TestClientTodayCandles:
    def test_candles_and_open_from_the_tape(self) -> None:
        client = bare_client(EVENTS)
        candles = client.today_candles("ATLC", minutes=15)
        assert [c.volume for c in candles] == [1000.0, 500.0]
        assert all(c.timestamp is not None and c.timestamp.tzinfo for c in candles)
        assert client.today_open("ATLC") == 5.10
        stream: FakeTradeStream = client.streaming  # type: ignore[assignment]
        assert stream.subscribed == [649, 649]
        assert len(stream.unsubscribed) == 2

    def test_empty_day(self) -> None:
        client = bare_client([])
        assert client.today_candles("ATLC") == []
        assert client.today_open("ATLC") is None

    def test_invalid_minutes_fail_before_subscribing(self) -> None:
        client = bare_client(EVENTS)
        with pytest.raises(ValueError):
            client.today_candles("ATLC", minutes=7)
        assert client.streaming.subscribed == []  # type: ignore[attr-defined]


@pytest.mark.usefixtures("fast_tape")
class TestMcpTodayCandles:
    def test_returns_candles_open_volume_and_trade_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mcp_server, "_client", bare_client(EVENTS))
        result = mcp_server.today_candles("atlc", minutes=15)
        assert {k: result[k] for k in ("symbol", "minutes", "open", "volume", "trades")} == {
            "symbol": "ATLC",
            "minutes": 15,
            "open": 5.10,
            "volume": 1500.0,
            "trades": 5,
        }
        assert [c["open"] for c in result["candles"]] == [5.10, 5.25]
        tool = mcp_server.app._tool_manager.get_tool("today_candles")
        assert tool is not None
        assert tool.description.startswith(
            "Today's intraday candles built from the exchange trade tape. Use this for "
            "today's real open and intraday prices; historical_prices only has past days "
            "and its open is the previous close."
        )
