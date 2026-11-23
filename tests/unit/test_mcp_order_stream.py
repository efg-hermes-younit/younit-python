"""MCP stock order tools: order status from one shared live order stream.

A fake streaming client stands in for Lightstreamer. Fund tools never use the stream.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from younit.mcp_server import server as mcp_server
from younit.mcp_server.safety import DailyOrderCounter, FundPriceCache, SafetySettings
from younit.models.funds import Fund
from younit.models.orders import Order
from younit.models.streaming import OrderUpdate, Subscription

ORDER_ID = 1001


def _raw(order_id: int, status: str = "Accepted", executed: int = 0) -> dict[str, str | None]:
    return {
        "command": "UPDATE",
        "key": str(order_id),
        "m_OrderNumber": str(order_id),
        "m_OrderStatusUI": status,
        "m_OrderQuantity": "10",
        "m_OrderExecQuantity": str(executed),
    }


class FakeLsSubscription:
    def __init__(self, subscribed: bool) -> None:
        self.subscribed = subscribed
        self.active = True

    def isSubscribed(self) -> bool:  # noqa: N802
        return self.subscribed

    def isActive(self) -> bool:  # noqa: N802
        return self.active


class FakeStreaming:
    """subscribe_orders/unsubscribe with a snapshot pushed on subscribe."""

    def __init__(self) -> None:
        self.subscribed_default = True
        self.fail: Exception | None = None
        self.snapshot: list[dict[str, str | None]] = []
        self.subs: list[Subscription] = []
        self.active: list[Subscription] = []
        self.unsubscribed: list[Subscription] = []
        self.max_active = 0

    def subscribe_orders(
        self,
        on_update: Callable[[OrderUpdate], None],
        on_error: Callable[[Exception], None] | None = None,
    ) -> Subscription:
        if self.fail is not None:
            raise self.fail
        sub = Subscription(
            stream_type="ActiveOrders", item="po1", on_update=on_update, on_error=on_error
        )
        sub._ls_subscription = FakeLsSubscription(self.subscribed_default)
        self.subs.append(sub)
        self.active.append(sub)
        self.max_active = max(self.max_active, len(self.active))
        for raw in self.snapshot:
            on_update(OrderUpdate({**raw, "command": "ADD"}))
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self.unsubscribed.append(sub)
        if sub in self.active:
            self.active.remove(sub)

    def push(self, raw: dict[str, str | None]) -> None:
        for sub in list(self.active):
            sub.on_update(OrderUpdate(raw))


class StubClient:
    def __init__(self, streaming: FakeStreaming) -> None:
        self.streaming = streaming
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.during_call: Callable[[int], None] | None = None
        self.closed = False

    def _order(self, name: str, kwargs: dict[str, Any], order_id: int = ORDER_ID) -> int:
        self.calls.append((name, kwargs))
        if self.during_call is not None:
            self.during_call(order_id)
        return order_id

    def buy(self, **kwargs: Any) -> Order:
        oid = self._order("buy", kwargs)
        return Order(order_id=oid, quantity=kwargs["qty"], price=kwargs["limit"])

    def sell(self, **kwargs: Any) -> Order:
        oid = self._order("sell", kwargs)
        return Order(order_id=oid, quantity=kwargs["qty"], price=kwargs["limit"])

    def cancel_order(self, order_id: int) -> bool:
        self._order("cancel_order", {"order_id": order_id}, order_id)
        return True

    def get_order(self, order_id: int) -> Order:
        return Order(quantity=10, price=5.0)

    def amend_order(self, order_id: int, **kwargs: Any) -> bool:
        self._order("amend_order", {"order_id": order_id, **kwargs}, order_id)
        return True

    def list_funds(self, market_id: int | None = None) -> list[Fund]:
        return [Fund(securityID=7, price=5.0)]

    def buy_fund(self, **kwargs: Any) -> Order:
        self.calls.append(("buy_fund", kwargs))
        return Order(order_id=2001, fund_id=7, quantity=kwargs["qty"], price=kwargs["price"])

    def sell_fund(self, **kwargs: Any) -> Order:
        self.calls.append(("sell_fund", kwargs))
        return Order(order_id=2002, fund_id=7, quantity=kwargs["qty"], price=kwargs["price"])

    def cancel_fund_order(self, order_id: int) -> bool:
        self.calls.append(("cancel_fund_order", {"order_id": order_id}))
        return True

    def close(self) -> None:
        self.closed = True


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    content = asyncio.run(mcp_server.app.call_tool(name, arguments))
    return content[1]["result"] if "result" in content[1] else content[1]


BUY = {"symbol": "COMI", "qty": 10, "limit": 5.0}


@pytest.fixture
def streaming() -> FakeStreaming:
    return FakeStreaming()


@pytest.fixture
def stream() -> Iterator[mcp_server._OrderStream]:
    instance = mcp_server._OrderStream(
        up_timeout=0.3, status_timeout=0.4, idle_timeout=60, poll_interval=0.01
    )
    yield instance
    instance.stop()


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, streaming: FakeStreaming, stream: mcp_server._OrderStream
) -> Iterator[StubClient]:
    monkeypatch.setenv("EFG_MCP_READONLY", "false")
    monkeypatch.setenv("EFG_MCP_MAX_ORDER_VALUE_EGP", "1000")
    monkeypatch.setenv("EFG_MCP_MAX_DAILY_ORDERS", "100")
    stub = StubClient(streaming)
    monkeypatch.setattr(mcp_server, "_client", stub)
    monkeypatch.setattr(mcp_server, "_safety", SafetySettings())
    monkeypatch.setattr(mcp_server, "_order_counter", DailyOrderCounter())
    monkeypatch.setattr(mcp_server, "_fund_prices", FundPriceCache())
    monkeypatch.setattr(mcp_server, "_order_stream", stream)
    mcp_server.configure_write_tools(mcp_server._safety)
    yield stub
    mcp_server._remove_write_tools()


class TestStockOrderStatus:
    def test_update_that_arrived_before_the_call_returned_is_used(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        client.during_call = lambda oid: streaming.push(_raw(oid, "Accepted"))
        result = _call("buy", BUY)
        assert result["order_id"] == ORDER_ID
        assert result["live_status"] == {
            "status_ui": "Accepted",
            "executed_quantity": 0,
            "quantity": 10,
        }
        assert "hint" not in result

    def test_update_that_arrives_while_waiting_is_used(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        def _later(oid: int) -> None:
            threading.Timer(0.1, streaming.push, [_raw(oid, "Filled", executed=10)]).start()

        client.during_call = _later
        result = _call("sell", BUY)
        assert result["live_status"]["status_ui"] == "Filled"
        assert result["live_status"]["executed_quantity"] == 10

    def test_snapshot_updates_for_other_orders_are_ignored(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        streaming.snapshot = [_raw(555, "Filled"), _raw(556, "Rejected")]
        result = _call("buy", BUY)
        assert result["live_status"] == "unknown"

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("cancel_order", {"order_id": ORDER_ID}),
            ("amend_order", {"order_id": ORDER_ID, "qty": 20}),
        ],
    )
    def test_amend_and_cancel_ignore_updates_from_before_the_request(
        self, client: StubClient, streaming: FakeStreaming, tool: str, arguments: dict[str, Any]
    ) -> None:
        # The order's old status is in the snapshot; only a newer update counts.
        streaming.snapshot = [_raw(ORDER_ID, "Accepted")]
        client.during_call = lambda oid: streaming.push(_raw(oid, "Cancelled"))
        result = _call(tool, arguments)
        assert result["live_status"]["status_ui"] == "Cancelled"

    def test_timeout_gives_unknown_with_hint_and_order_id(self, client: StubClient) -> None:
        result = _call("buy", BUY)
        assert result["order_id"] == ORDER_ID
        assert result["live_status"] == "unknown"
        assert result["hint"] == (
            "Status not confirmed yet. Call streaming_orders(order_id=...) or list_orders to "
            "check. Do not place the order again."
        )


class TestStreamingNeverAffectsTheOrder:
    def test_streaming_failure_still_places_the_order_once(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        streaming.fail = RuntimeError("stream down")
        result = _call("buy", BUY)
        assert [name for name, _ in client.calls] == ["buy"]
        assert result["live_status"] == "unknown"
        assert result["hint"] == mcp_server.STATUS_UNKNOWN_HINT

    def test_subscription_not_up_in_time_still_places_the_order_once(
        self, client: StubClient, streaming: FakeStreaming, stream: mcp_server._OrderStream
    ) -> None:
        streaming.subscribed_default = False
        started = time.monotonic()
        result = _call("buy", BUY)
        elapsed = time.monotonic() - started
        assert [name for name, _ in client.calls] == ["buy"]
        assert result["live_status"] == "unknown"
        # Waited for the up check only, not for a status.
        assert stream.up_timeout <= elapsed < stream.up_timeout + stream.status_timeout

    def test_is_subscribed_raising_counts_as_not_up(
        self, client: StubClient, streaming: FakeStreaming, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(self: Any) -> bool:
            raise RuntimeError("lightstreamer error")

        monkeypatch.setattr(FakeLsSubscription, "isSubscribed", _boom)
        result = _call("buy", BUY)
        assert [name for name, _ in client.calls] == ["buy"]
        assert result["live_status"] == "unknown"

    def test_order_error_is_unchanged(
        self, client: StubClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _rejected(**kwargs: Any) -> Order:
            raise RuntimeError("exchange rejected")

        monkeypatch.setattr(client, "buy", _rejected)
        with pytest.raises(ToolError, match="exchange rejected"):
            _call("buy", BUY)


class TestOneSubscription:
    def test_one_subscription_across_several_stock_order_calls(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        _call("buy", BUY)
        _call("sell", BUY)
        _call("cancel_order", {"order_id": ORDER_ID})
        _call("amend_order", {"order_id": ORDER_ID, "qty": 20})
        assert len(streaming.subs) == 1
        assert streaming.max_active == 1

    def test_dropped_subscription_is_replaced_not_duplicated(
        self, client: StubClient, streaming: FakeStreaming, stream: mcp_server._OrderStream
    ) -> None:
        _call("buy", BUY)
        stream._on_error(RuntimeError("dropped"))
        _call("buy", BUY)
        assert len(streaming.subs) == 2
        assert streaming.unsubscribed == [streaming.subs[0]]
        assert streaming.max_active == 1

    def test_unsubscribes_after_the_idle_timeout(
        self, client: StubClient, streaming: FakeStreaming, stream: mcp_server._OrderStream
    ) -> None:
        stream.idle_timeout = 0.2
        client.during_call = lambda oid: streaming.push(_raw(oid, "Accepted"))
        _call("buy", BUY)
        assert len(streaming.active) == 1
        deadline = time.monotonic() + 3
        while streaming.active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert streaming.active == []
        assert streaming.unsubscribed == [streaming.subs[0]]

    def test_shutdown_unsubscribes_and_closes_the_client(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        _call("buy", BUY)
        mcp_server.shutdown()
        assert streaming.active == []
        assert client.closed


class TestFundTools:
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("buy_fund", {"fund_id": 7, "qty": 10, "price": 5.0}),
            ("sell_fund", {"fund_id": 7, "qty": 10, "price": 5.0}),
            ("cancel_fund_order", {"order_id": 2001}),
        ],
    )
    def test_fund_tools_never_subscribe_and_return_the_fund_hint(
        self, client: StubClient, streaming: FakeStreaming, tool: str, arguments: dict[str, Any]
    ) -> None:
        result = _call(tool, arguments)
        assert streaming.subs == []
        assert result["hint"] == (
            "Fund orders are processed at the fund's daily price, not instantly. Check the "
            "status later with list_orders or the fund order history; do not place the order "
            "again."
        )
        assert "live_status" not in result


class TestStreamingOrdersTool:
    def test_returns_only_the_requested_order_and_unsubscribes(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        streaming.snapshot = [_raw(5, "Filled"), _raw(7, "Accepted")]
        result = mcp_server.streaming_orders(timeout_seconds=1, order_id=7)
        assert result is not None
        assert result["order_number"] == "7"
        assert result["status_ui"] == "Accepted"
        assert streaming.active == []

    def test_timeout_returns_none_and_unsubscribes(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        streaming.snapshot = [_raw(5, "Filled")]
        assert mcp_server.streaming_orders(timeout_seconds=0.1, order_id=7) is None
        assert len(streaming.subs) == 1
        assert streaming.active == []

    def test_error_while_waiting_still_unsubscribes(
        self, client: StubClient, streaming: FakeStreaming, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FailingEvent(threading.Event):
            def wait(self, timeout: float | None = None) -> bool:
                raise RuntimeError("interrupted")

        monkeypatch.setattr(mcp_server.threading, "Event", _FailingEvent)
        with pytest.raises(RuntimeError, match="interrupted"):
            mcp_server.streaming_orders(timeout_seconds=1)
        assert len(streaming.subs) == 1
        assert streaming.active == []

    @pytest.mark.parametrize(("requested", "used"), [(999, 30.0), (12.5, 12.5), (-3, 0.0)])
    def test_timeout_is_clamped_to_30_seconds(
        self,
        client: StubClient,
        monkeypatch: pytest.MonkeyPatch,
        requested: float,
        used: float,
    ) -> None:
        waits: list[float | None] = []

        class _RecordingEvent(threading.Event):
            def wait(self, timeout: float | None = None) -> bool:
                waits.append(timeout)
                return False

        monkeypatch.setattr(mcp_server.threading, "Event", _RecordingEvent)
        mcp_server.streaming_orders(timeout_seconds=requested)
        assert waits == [used]

    def test_uses_the_shared_subscription_when_it_is_up(
        self, client: StubClient, streaming: FakeStreaming
    ) -> None:
        client.during_call = lambda oid: streaming.push(_raw(oid, "Accepted"))
        _call("buy", BUY)
        result = mcp_server.streaming_orders(timeout_seconds=1, order_id=ORDER_ID)
        assert result is not None
        assert result["status_ui"] == "Accepted"
        assert len(streaming.subs) == 1
        assert streaming.max_active == 1


class TestOrderToolDescriptions:
    """Each order tool's description names what it returns, and the result has it."""

    @pytest.mark.parametrize(
        ("tool", "arguments", "order_keys"),
        [
            ("buy", BUY, {"order_id", "symbol", "status_text", "filled_quantity"}),
            ("sell", BUY, {"order_id", "symbol", "status_text", "filled_quantity"}),
            ("amend_order", {"order_id": ORDER_ID, "qty": 20}, {"success", "order_id"}),
            ("cancel_order", {"order_id": ORDER_ID}, {"success", "order_id"}),
        ],
    )
    def test_stock_tools_describe_live_status(
        self, client: StubClient, tool: str, arguments: dict[str, Any], order_keys: set[str]
    ) -> None:
        description = " ".join(_description(tool).split())
        for text in ("live_status", "streaming_orders(order_id=...)", "list_orders", "hint"):
            assert text in description, (tool, text)
        result = _call(tool, arguments)
        assert order_keys | {"live_status", "hint"} <= set(result)
        for key in order_keys:
            assert key in description, (tool, key)

    @pytest.mark.parametrize(
        ("tool", "arguments", "order_keys"),
        [
            ("buy_fund", {"fund_id": 7, "qty": 10, "price": 5.0}, {"order_id", "fund_id"}),
            ("sell_fund", {"fund_id": 7, "qty": 10, "price": 5.0}, {"order_id", "fund_id"}),
            ("cancel_fund_order", {"order_id": 2001}, {"success", "order_id"}),
        ],
    )
    def test_fund_tools_describe_the_hint(
        self, client: StubClient, tool: str, arguments: dict[str, Any], order_keys: set[str]
    ) -> None:
        description = " ".join(_description(tool).split())
        for text in ("hint", "daily price", "list_orders", "do not place the order again"):
            assert text in description, (tool, text)
        assert "live_status" not in description
        result = _call(tool, arguments)
        assert order_keys | {"hint"} <= set(result)
        for key in order_keys:
            assert key in description, (tool, key)


def _description(tool: str) -> str:
    registered = mcp_server.app._tool_manager.get_tool(tool)
    assert registered is not None
    return registered.description
