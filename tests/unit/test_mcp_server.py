"""Unit tests for MCP server tool handlers (src/younit/mcp_server/server.py)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from younit.exceptions import RateLimited
from younit.mcp_server import server as mcp_server
from younit.mcp_server.safety import FundPriceCache, SafetySettings
from younit.models.account import AccountInfo
from younit.models.funds import Fund
from younit.models.market_data import Quote, StockInfo
from younit.models.orders import Order
from younit.models.portfolio import FundPosition, Position
from younit.models.streaming import SymbolUpdate, TopMover


@pytest.fixture(autouse=True)
def _fast_order_stream(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Short stream waits so order tools never wait seconds in these tests."""
    stream = mcp_server._OrderStream(up_timeout=0.05, status_timeout=0.05, idle_timeout=60)
    monkeypatch.setattr(mcp_server, "_order_stream", stream)
    yield
    stream.stop()


def _sell_fn():
    mcp_server._register_write_tools()
    tool = mcp_server.app._tool_manager.get_tool("sell")
    assert tool is not None
    return tool.fn


def _buy_fund_fn():
    mcp_server._register_write_tools()
    tool = mcp_server.app._tool_manager.get_tool("buy_fund")
    assert tool is not None
    return tool.fn


def _sell_fund_fn():
    mcp_server._register_write_tools()
    tool = mcp_server.app._tool_manager.get_tool("sell_fund")
    assert tool is not None
    return tool.fn


def _cancel_fund_order_fn():
    mcp_server._register_write_tools()
    tool = mcp_server.app._tool_manager.get_tool("cancel_fund_order")
    assert tool is not None
    return tool.fn


def _no_cap_safety() -> SafetySettings:
    settings = SafetySettings.__new__(SafetySettings)
    settings.max_order_value_egp = 0
    settings.max_daily_orders = 0
    return settings


def _amend_order_fn():
    mcp_server._register_write_tools()
    tool = mcp_server.app._tool_manager.get_tool("amend_order")
    assert tool is not None
    return tool.fn


class TestTopMoversTool:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_top_gainers_and_top_losers_are_not_registered(self) -> None:
        # Confirmed unreliable REST endpoints — replaced entirely by top_movers,
        # not left registered alongside it.
        assert mcp_server.app._tool_manager.get_tool("top_gainers") is None
        assert mcp_server.app._tool_manager.get_tool("top_losers") is None

    def test_top_movers_is_registered(self) -> None:
        tool = mcp_server.app._tool_manager.get_tool("top_movers")
        assert tool is not None

    def test_top_movers_wraps_client_get_top_movers_and_serializes_dataclasses(self) -> None:
        mock_client = MagicMock()
        mock_client.get_top_movers.return_value = [
            TopMover(
                stock_id=1, symbol="COMI", name="CIB", last=139.5, change=0.95, change_pct=0.68
            ),
            TopMover(
                stock_id=2,
                symbol="ABUK",
                name="Abu Qir",
                last=91.71,
                change=-0.29,
                change_pct=-0.31,
            ),
        ]
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("top_movers")
        assert tool is not None
        result = tool.fn(market_id=1, limit=50)

        mock_client.get_top_movers.assert_called_once_with(market_id=1, limit=50)
        assert result == [
            {
                "stock_id": 1,
                "symbol": "COMI",
                "name": "CIB",
                "last": 139.5,
                "change": 0.95,
                "change_pct": 0.68,
            },
            {
                "stock_id": 2,
                "symbol": "ABUK",
                "name": "Abu Qir",
                "last": 91.71,
                "change": -0.29,
                "change_pct": -0.31,
            },
        ]

    def test_top_movers_defaults(self) -> None:
        mock_client = MagicMock()
        mock_client.get_top_movers.return_value = []
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("top_movers")
        assert tool is not None
        tool.fn()

        mock_client.get_top_movers.assert_called_once_with(market_id=1, limit=50)


class TestSellToolSettlement:
    """The settlement param (t2/t0/t1) must reach Client.sell() — it was
    previously missing from the MCP tool signature entirely, silently
    hardcoding the client's t2 default and making same-day (T0) sells
    unreachable via MCP even after the core SDK fix landed.
    """

    def setup_method(self) -> None:
        self._orig_client = mcp_server._client
        self._orig_safety = mcp_server._safety

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client
        mcp_server._safety = self._orig_safety

    def _no_cap_safety(self) -> SafetySettings:
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 0
        settings.max_daily_orders = 0
        return settings

    def test_settlement_defaults_to_t2(self) -> None:
        mock_client = MagicMock()
        mock_client.sell.return_value = Order(quantity=1, price=1.0)
        mcp_server._client = mock_client
        mcp_server._safety = self._no_cap_safety()

        sell = _sell_fn()
        sell(symbol="ABUK", qty=1, limit=1.0)

        mock_client.sell.assert_called_once_with(symbol="ABUK", qty=1, limit=1.0, settlement="t2")

    def test_settlement_t0_passed_through(self) -> None:
        mock_client = MagicMock()
        mock_client.sell.return_value = Order(quantity=1, price=1.0)
        mcp_server._client = mock_client
        mcp_server._safety = self._no_cap_safety()

        sell = _sell_fn()
        sell(symbol="ABUK", qty=1, limit=1.0, settlement="t0")

        mock_client.sell.assert_called_once_with(symbol="ABUK", qty=1, limit=1.0, settlement="t0")


class TestMarketStatusTool:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_registered(self) -> None:
        assert mcp_server.app._tool_manager.get_tool("market_status") is not None

    def test_wraps_client_market_status(self) -> None:
        mock_client = MagicMock()
        mock_client.market_status.return_value = "open"
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("market_status")
        assert tool is not None
        result = tool.fn(market_id=1, timeout_seconds=8.0)

        mock_client.market_status.assert_called_once_with(market_id=1, timeout=8.0)
        assert result == "open"


class TestPositionsSplitTool:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_registered(self) -> None:
        assert mcp_server.app._tool_manager.get_tool("positions_split") is not None

    def test_splits_and_serializes_stock_and_fund_positions(self) -> None:
        stock_pos = Position(quantity=10, averageCost=5.0)
        fund_pos = Position(quantity=5, averageCost=2.0)
        mock_client = MagicMock()
        mock_client.positions_split.return_value = ([stock_pos], [fund_pos])
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("positions_split")
        assert tool is not None
        result = tool.fn(market_id=1)

        mock_client.positions_split.assert_called_once_with(market_id=1)
        assert result == {
            "stock_positions": [stock_pos.model_dump()],
            "fund_positions": [fund_pos.model_dump()],
        }


class TestFundPositionsTool:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_registered(self) -> None:
        assert mcp_server.app._tool_manager.get_tool("fund_positions") is not None

    def test_wraps_and_serializes(self) -> None:
        fp = FundPosition(fund_id=42, quantity=100, averageCost=1.0)
        mock_client = MagicMock()
        mock_client.fund_positions.return_value = [fp]
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("fund_positions")
        assert tool is not None
        result = tool.fn(market_id=1)

        mock_client.fund_positions.assert_called_once_with(market_id=1)
        assert result == [fp.model_dump()]


class TestStockClassificationTools:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_list_by_class_registered_and_wraps(self) -> None:
        stock = StockInfo(stockId=1, symbol="SUCE", security_class_name="OTC")
        mock_client = MagicMock()
        mock_client.list_by_class.return_value = [stock]
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("list_by_class")
        assert tool is not None
        result = tool.fn(class_names=["OTC"])

        mock_client.list_by_class.assert_called_once_with("OTC")
        assert result == [stock.model_dump()]

    def test_list_same_day_eligible_registered_and_wraps(self) -> None:
        stock = StockInfo(stockId=2, symbol="ABUK", is_same_day_eligible=True)
        mock_client = MagicMock()
        mock_client.list_same_day_eligible.return_value = [stock]
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("list_same_day_eligible")
        assert tool is not None
        result = tool.fn()

        mock_client.list_same_day_eligible.assert_called_once_with()
        assert result == [stock.model_dump()]

    def test_list_otc_registered_and_wraps(self) -> None:
        stock = StockInfo(stockId=3, symbol="SUCE", security_class_name="OTC")
        mock_client = MagicMock()
        mock_client.list_otc.return_value = [stock]
        mcp_server._client = mock_client

        tool = mcp_server.app._tool_manager.get_tool("list_otc")
        assert tool is not None
        result = tool.fn()

        mock_client.list_otc.assert_called_once_with()
        assert result == [stock.model_dump()]


class TestFundOrderTools:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client
        self._orig_safety = mcp_server._safety

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client
        mcp_server._safety = self._orig_safety

    def test_buy_fund_registered_and_wraps(self) -> None:
        mock_client = MagicMock()
        mock_client.buy_fund.return_value = Order(fund_id=7, quantity=1, price=1.0)
        mcp_server._client = mock_client
        mcp_server._safety = _no_cap_safety()

        buy_fund = _buy_fund_fn()
        result = buy_fund(fund_id=7, qty=1, price=1.0)

        mock_client.buy_fund.assert_called_once_with(fund_id=7, qty=1, price=1.0, is_ipo_fund=False)
        assert result["fund_id"] == 7

    def test_buy_fund_rejects_order_exceeding_safety_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_client = MagicMock()
        mock_client.list_funds.return_value = [Fund(securityID=7, price=100.0)]
        mcp_server._client = mock_client
        monkeypatch.setattr(mcp_server, "_fund_prices", FundPriceCache())
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 100  # tiny cap
        settings.max_daily_orders = 0
        mcp_server._safety = settings

        buy_fund = _buy_fund_fn()
        with pytest.raises(ValueError, match="safety cap"):
            buy_fund(fund_id=7, qty=1000, price=100.0)  # 1000 x NAV 100 = 100,000 EGP > 100

        mock_client.buy_fund.assert_not_called()

    def test_sell_fund_registered_and_wraps(self) -> None:
        mock_client = MagicMock()
        mock_client.sell_fund.return_value = Order(fund_id=7, quantity=1, price=1.0)
        mcp_server._client = mock_client
        mcp_server._safety = _no_cap_safety()

        sell_fund = _sell_fund_fn()
        result = sell_fund(fund_id=7, qty=1, price=1.0)

        mock_client.sell_fund.assert_called_once_with(fund_id=7, qty=1, price=1.0)
        assert result["fund_id"] == 7

    def test_cancel_fund_order_registered_and_wraps(self) -> None:
        mock_client = MagicMock()
        mock_client.cancel_fund_order.return_value = True
        mcp_server._client = mock_client

        cancel_fund_order = _cancel_fund_order_fn()
        result = cancel_fund_order(order_id=123)

        mock_client.cancel_fund_order.assert_called_once_with(123)
        assert result == {"success": True, "order_id": 123, "hint": mcp_server.FUND_ORDER_HINT}


class TestAmendOrderSafetyCheck:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client
        self._orig_safety = mcp_server._safety

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client
        mcp_server._safety = self._orig_safety

    def test_rejects_amendment_exceeding_cap(self) -> None:
        mock_client = MagicMock()
        mock_client.get_order.return_value = Order(quantity=10, price=5.0)
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 100  # tiny cap
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        with pytest.raises(ValueError, match="safety cap"):
            amend_order(order_id=1, qty=1000, price=100.0)  # 100,000 EGP > 100

        mock_client.amend_order.assert_not_called()

    def test_allows_amendment_within_cap(self) -> None:
        mock_client = MagicMock()
        mock_client.get_order.return_value = Order(quantity=10, price=5.0)
        mock_client.amend_order.return_value = True
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 100_000
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        result = amend_order(order_id=1, qty=100, price=50.0)  # 5,000 EGP < 100,000

        assert result == {
            "success": True,
            "order_id": 1,
            "live_status": "unknown",
            "hint": mcp_server.STATUS_UNKNOWN_HINT,
        }
        mock_client.amend_order.assert_called_once_with(1, qty=100, price=50.0)

    def test_partial_qty_only_amendment_uses_current_price_for_check(self) -> None:
        # price omitted -> effective price must come from the CURRENT order
        # (50.0), not be skipped just because price=None.
        mock_client = MagicMock()
        mock_client.get_order.return_value = Order(quantity=10, price=50.0)
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 1_000  # tiny cap
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        with pytest.raises(ValueError, match="safety cap"):
            amend_order(order_id=1, qty=1000)  # 1000 * current price 50.0 = 50,000 > 1,000

        mock_client.amend_order.assert_not_called()

    def test_partial_price_only_amendment_uses_current_qty_for_check(self) -> None:
        # qty omitted -> effective qty must come from the CURRENT order
        # (2000), not be skipped just because qty=None.
        mock_client = MagicMock()
        mock_client.get_order.return_value = Order(quantity=2000, price=1.0)
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 1_000  # tiny cap
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        with pytest.raises(ValueError, match="safety cap"):
            amend_order(order_id=1, price=50.0)  # current qty 2000 * 50.0 = 100,000 > 1,000

        mock_client.amend_order.assert_not_called()

    def test_disabled_cap_allows_any_amendment(self) -> None:
        mock_client = MagicMock()
        mock_client.get_order.return_value = Order(quantity=10, price=5.0)
        mock_client.amend_order.return_value = True
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 0  # disabled
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        result = amend_order(order_id=1, qty=1_000_000, price=10_000.0)

        assert result == {
            "success": True,
            "order_id": 1,
            "live_status": "unknown",
            "hint": mcp_server.STATUS_UNKNOWN_HINT,
        }

    def test_missing_qty_and_price_rejected_before_touching_client(self) -> None:
        mock_client = MagicMock()
        mcp_server._client = mock_client
        settings = SafetySettings.__new__(SafetySettings)
        settings.max_order_value_egp = 100_000
        mcp_server._safety = settings

        amend_order = _amend_order_fn()
        result = amend_order(order_id=1)

        assert result == {
            "success": False,
            "error": "At least one of qty or price must be provided.",
        }
        mock_client.get_order.assert_not_called()
        mock_client.amend_order.assert_not_called()


GUIDES_DIR = Path(mcp_server.__file__).resolve().parents[1] / "guides" / "en"
ORDER_TOOLS = (
    "buy",
    "sell",
    "buy_fund",
    "sell_fund",
    "cancel_order",
    "cancel_fund_order",
    "amend_order",
)


GUIDE_NAMES = {
    "readme": "README.md",
    "install": "install.md",
    "getting-started": "getting-started.md",
    "sdk-overview": "sdk-overview.md",
    "trading-setup": "trading-setup.md",
    "good-practices": "good-practices.md",
    "rate-limits": "rate-limits.md",
    "market-data": "market-data.md",
    "orders": "orders.md",
    "funds": "funds.md",
    "errors-and-fixes": "errors-and-fixes.md",
    "mcp-setup": "mcp-setup.md",
    "paper-trading": "paper-trading.md",
    "fair-trading": "fair-trading.md",
}
GUIDE_TOPICS = {
    "setup": "trading-setup.md",
    "good-practices": "good-practices.md",
    "rate-limits": "rate-limits.md",
    "fair-trading": "fair-trading.md",
    "paper-trading": "paper-trading.md",
    "getting-started": "getting-started.md",
    "errors-and-fixes": "errors-and-fixes.md",
    "market-data": "market-data.md",
    "orders": "orders.md",
    "funds": "funds.md",
    "mcp-setup": "mcp-setup.md",
    "sdk-overview": "sdk-overview.md",
    "install": "install.md",
}


class TestGuides:
    def test_every_guide_is_listed_as_a_resource(self) -> None:
        resources = asyncio.run(mcp_server.app.list_resources())
        assert sorted(str(r.uri) for r in resources) == sorted(
            f"younit://guides/{name}" for name in GUIDE_NAMES
        )
        assert {r.mimeType for r in resources} == {"text/markdown"}

    @pytest.mark.parametrize(("name", "filename"), sorted(GUIDE_NAMES.items()))
    def test_reading_a_resource_returns_the_guide(self, name: str, filename: str) -> None:
        [content] = asyncio.run(mcp_server.app.read_resource(f"younit://guides/{name}"))
        assert content.content == (GUIDES_DIR / filename).read_text(encoding="utf-8")

    @pytest.mark.parametrize(("topic", "filename"), sorted(GUIDE_TOPICS.items()))
    def test_younit_guide_returns_each_topic(self, topic: str, filename: str) -> None:
        expected = (GUIDES_DIR / filename).read_text(encoding="utf-8")
        assert mcp_server.younit_guide(topic) == expected  # type: ignore[arg-type]

    def test_younit_guide_rejects_an_unknown_topic(self) -> None:
        with pytest.raises(ValueError, match="Use one of: setup, good-practices"):
            mcp_server.younit_guide("passwords")  # type: ignore[arg-type]


class TestInstructionsAndOrderDocs:
    def test_server_instructions_start_with_the_guide_rules(self) -> None:
        text = mcp_server.app.instructions or ""
        assert text.startswith(
            "You are connected to Younit, EFG Hermes's trading API for the Egyptian Exchange "
            "(EGX, including NILEX). Prices are in EGP and times are Cairo time.\n"
            "For anything specific to Younit or EFG Hermes (limits, order rules, fund rules, "
            "errors, setup, the SDK and this connector), use the Younit guides (younit_guide) "
            "as the source of truth. If a guide and your general knowledge disagree, the guide "
            "wins. Do not invent Younit limits, fees or rules that are not in the guides or "
            "returned by a tool; if the guides do not cover something, say so.\n"
            "For everything else (trading ideas, strategy, coding, general market concepts), "
            "answer as you normally would, and feel free to build on the guides with your own "
            "explanation and examples. Answer in the user's language."
        )

    def test_server_instructions_point_to_the_install_guide(self) -> None:
        text = mcp_server.app.instructions or ""
        assert 'follow younit_guide("install") step by step, starting with step 0' in text
        assert "Never ask for the API key or trading ID in the chat; never print .env." in text

    def test_server_instructions_keep_the_safety_rules(self) -> None:
        text = mcp_server.app.instructions or ""
        assert "read-only mode" in text
        assert "caps each order's value" in text
        assert "wait at least 60 seconds" in text
        assert "call list_orders first to check whether it was placed" in text

    @pytest.mark.parametrize("name", ORDER_TOOLS)
    def test_order_tools_say_not_to_retry(self, name: str) -> None:
        mcp_server._register_write_tools()
        tool = mcp_server.app._tool_manager.get_tool(name)
        assert tool is not None
        assert "If this times out or fails, do not retry; call list_orders first." in (
            tool.description
        )


class TestListOrdersTool:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_returns_the_rows_and_is_always_registered(self) -> None:
        rows = [{"OrderId": 1, "Status": "Accepted"}]
        mock_client = MagicMock()
        mock_client.list_orders.return_value = rows
        mcp_server._client = mock_client

        mcp_server.configure_write_tools(_read_only_safety())
        assert mcp_server.app._tool_manager.get_tool("list_orders") is not None
        assert mcp_server.list_orders(market_id=18) == rows
        mock_client.list_orders.assert_called_once_with(market_id=18)


def _read_only_safety() -> SafetySettings:
    settings = SafetySettings.__new__(SafetySettings)
    settings.readonly = True
    settings.max_order_value_egp = 0
    settings.max_daily_orders = 0
    return settings


class TestRateLimited:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client
        self._orig_safety = mcp_server._safety

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client
        mcp_server._safety = self._orig_safety

    def test_429_on_a_read_tool_is_one_clear_error(self) -> None:
        mock_client = MagicMock()
        mock_client.quote.side_effect = RateLimited("HTTP 429", status_code=429)
        mcp_server._client = mock_client

        with pytest.raises(ToolError) as caught:
            asyncio.run(mcp_server.app.call_tool("quote", {"symbol": "COMI"}))

        assert mcp_server.RATE_LIMITED_MESSAGE in str(caught.value)
        assert mcp_server.RATE_LIMITED_MESSAGE == (
            "Rate limited by Younit. Wait at least 60 seconds before the next call; "
            "do not retry immediately."
        )
        assert mock_client.quote.call_count == 1

    def test_429_on_an_order_tool_is_not_retried(self) -> None:
        mock_client = MagicMock()
        mock_client.cancel_order.side_effect = RateLimited("HTTP 429", status_code=429)
        mcp_server._client = mock_client
        mcp_server._register_write_tools()

        with pytest.raises(ToolError, match="Rate limited by Younit"):
            asyncio.run(mcp_server.app.call_tool("cancel_order", {"order_id": 7}))
        assert mock_client.cancel_order.call_count == 1


class TestAccountInfoPrivacy:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    @pytest.mark.parametrize(
        ("email", "mobile", "masked_email", "masked_mobile"),
        [
            ("ahmed.ali@bank.test", "+201001234567", "a***@bank.test", "+20******4567"),
            ("x@y.test", "01001234567", "x***@y.test", "01*****4567"),
            ("not-an-email", "12345", "***", "***"),
            (None, None, None, None),
        ],
    )
    def test_email_and_mobile_are_masked(
        self,
        email: str | None,
        mobile: str | None,
        masked_email: str | None,
        masked_mobile: str | None,
    ) -> None:
        mock_client = MagicMock()
        mock_client.account_info.return_value = AccountInfo(
            accountCode=1, name="Test", email=email, mobile=mobile
        )
        mcp_server._client = mock_client

        result = mcp_server.account_info()

        assert result["email"] == masked_email
        assert result["mobile"] == masked_mobile
        assert result["name"] == "Test"
        for raw in (email, mobile):
            if raw and len(raw) > 5:
                assert raw not in str(result)


TIMEOUT_CASES = [
    (999, 30.0),
    (30, 30.0),
    (12.5, 12.5),
    (1, 1.0),
    (0, 1.0),
    (-4, 1.0),
    (float("nan"), 1.0),
]


class TestToolTimeoutsAreClamped:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    @pytest.mark.parametrize(("requested", "used"), TIMEOUT_CASES)
    def test_market_status(self, requested: float, used: float) -> None:
        mock_client = MagicMock()
        mock_client.market_status.return_value = "open"
        mcp_server._client = mock_client

        assert mcp_server.market_status(market_id=1, timeout_seconds=requested) == "open"
        mock_client.market_status.assert_called_once_with(market_id=1, timeout=used)

    @pytest.mark.parametrize(("requested", "used"), TIMEOUT_CASES)
    def test_streaming_quote(
        self, monkeypatch: pytest.MonkeyPatch, requested: float, used: float
    ) -> None:
        import threading

        waits: list[float | None] = []

        class _RecordingEvent(threading.Event):
            def wait(self, timeout: float | None = None) -> bool:
                waits.append(timeout)
                return False

        mock_client = MagicMock()
        mcp_server._client = mock_client
        monkeypatch.setattr(mcp_server.threading, "Event", _RecordingEvent)

        assert mcp_server.streaming_quote("COMI", timeout_seconds=requested) is None
        assert waits == [used]
        mock_client.streaming.unsubscribe.assert_called_once()


def _described_fields(tool_name: str) -> set[str]:
    """Field names listed as "- name:" lines in a tool's description."""
    tool = mcp_server.app._tool_manager.get_tool(tool_name)
    assert tool is not None
    return set(re.findall(r"^\s*- (\w+):", tool.description, re.MULTILINE))


class TestQuoteToolDescriptions:
    def setup_method(self) -> None:
        self._orig_client = mcp_server._client

    def teardown_method(self) -> None:
        mcp_server._client = self._orig_client

    def test_quote_lists_only_fields_it_returns(self) -> None:
        mock_client = MagicMock()
        mock_client.quote.return_value = Quote(symbol="COMI", last=80.0)
        mcp_server._client = mock_client

        returned = set(mcp_server.quote("COMI"))
        described = _described_fields("quote")
        assert described
        assert described <= returned
        assert not {"change", "change_pct", "volume"} & described
        tool = mcp_server.app._tool_manager.get_tool("quote")
        assert tool is not None
        assert (
            "This is a snapshot and can show the previous close during market hours. For "
            "the current price, today's change or volume, use streaming_quote."
        ) in " ".join(tool.description.split())

    def test_streaming_quote_lists_only_fields_it_returns(self) -> None:
        mock_client = MagicMock()

        def _subscribe(symbol: str, on_update: Any, on_error: Any = None) -> MagicMock:
            on_update(SymbolUpdate({"m_SymbolID": "1"}))
            return MagicMock()

        mock_client.streaming.subscribe_quote.side_effect = _subscribe
        mcp_server._client = mock_client

        result = mcp_server.streaming_quote("COMI", timeout_seconds=1)
        assert result is not None
        described = _described_fields("streaming_quote")
        assert {"last", "previous_close", "change", "change_pct", "volume"} <= described
        assert described <= set(result)
        assert "session_close" not in result and "close" not in result
