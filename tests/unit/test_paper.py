"""Paper trading: fees, session, broker rules, funds, store, HTTP guard and Client hooks.

No network: the broker gets fake market data; Client tests use respx.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import conftest as conf
import pytest
import respx

from younit import _state
from younit.client import Client
from younit.config import Settings
from younit.enums import OperationType
from younit.exceptions import ConfigError, InsufficientFunds, InvalidOrder, NotFound, OrderRejected
from younit.http import PaperGuardClient, build_httpx_client
from younit.models.funds import Fund
from younit.models.market_data import LivePrice
from younit.models.orders import Order, OrderHistoryEntry
from younit.models.portfolio import BuyingPower, FundPosition, PortfolioSummary, Position
from younit.models.streaming import OrderUpdate, Subscription
from younit.paper import FeeModel, PaperAccountBusy, PaperTradingGuardError
from younit.paper import broker as broker_module
from younit.paper import session as session_module
from younit.paper.broker import PaperBroker
from younit.paper.engine import EngineAlreadyRunning, PaperEngine
from younit.paper.engine import main as engine_main
from younit.paper.funds import FundRules
from younit.paper.session import MarketSession
from younit.paper.store import PaperStore

CAIRO = ZoneInfo("Africa/Cairo")
# November 2026: 18 is a Wednesday, 19 Thursday, 20 Friday, 21 Saturday, 22 Sunday, 23 Monday.
WED, THU, FRI, SAT, SUN, MON = 18, 19, 20, 21, 22, 23
FUND_ID = 7


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=CAIRO)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Ticker:
    """Monotonic clock that moves 10 s per read, so the 2 s quote cache never hides a change."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 10.0
        return self.value


class Market:
    """Stand-in for live market data: live prices and the fund list."""

    STOCKS: ClassVar[dict[str, int]] = {
        "COMI": 101,
        "HRHO": 102,
        "ETEL": 103,
        "SWDY": 104,
        "ABUK": 105,
    }

    def __init__(self) -> None:
        self.prices = {
            symbol: LivePrice(
                stock_id=stock_id,
                symbol=symbol,
                name=f"{symbol} Co",
                last=100.0,
                min_price=90.0,
                max_price=110.0,
                market_id=1,
                source="stream",
            )
            for symbol, stock_id in self.STOCKS.items()
        }
        self.funds = [Fund(fund_id=FUND_ID, name="Gold Fund", nav=24.0)]
        self.fetches: list[list[tuple[str, int]]] = []
        # Set by a test: (store) checked on every fetch; True if its lock was held.
        self.watch_store: PaperStore | None = None
        self.fetched_under_lock = False
        self.before_fetch: Callable[[], object] | None = None

    def resolve(self, symbol: str, market_id: int | None) -> tuple[int, int]:
        return 1, self.STOCKS[symbol.upper()]

    def live_prices(self, keys: list[tuple[str, int]]) -> dict[tuple[str, int], LivePrice]:
        self.fetches.append(list(keys))
        if self.watch_store is not None and self.watch_store._file_lock.is_locked:
            self.fetched_under_lock = True
        if self.before_fetch is not None:
            hook, self.before_fetch = self.before_fetch, None
            hook()
        return {key: self.prices[key[0]] for key in keys}

    def list_funds(self) -> list[Fund]:
        return self.funds

    def set_last(self, symbol: str, last: float) -> None:
        self.prices[symbol] = self.prices[symbol].model_copy(update={"last": last})

    def set_nav(self, nav: float) -> None:
        self.funds = [Fund(fund_id=FUND_ID, name="Gold Fund", nav=nav)]


def make_broker(
    root: Path,
    clock: Clock,
    market: Market,
    *,
    cash: float = 100_000.0,
    session: MarketSession | None = None,
    fund_rules: FundRules | None = None,
    name_for: Callable[[str, int], str | None] | None = None,
) -> PaperBroker:
    return PaperBroker(
        store=PaperStore("acct", root=root),
        initial_cash=cash,
        resolve=market.resolve,
        live_prices=market.live_prices,
        list_funds=market.list_funds,
        session=session or MarketSession(),
        fund_rules=fund_rules,
        clock=clock,
        monotonic=Ticker(),
        name_for=name_for,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock(at(WED, 11))


@pytest.fixture
def market() -> Market:
    return Market()


@pytest.fixture
def broker(tmp_path: Path, clock: Clock, market: Market) -> PaperBroker:
    return make_broker(tmp_path, clock, market)


def _cash(broker: PaperBroker) -> float:
    return broker.portfolio().total_cash


def _history(root: Path) -> list[dict[str, Any]]:
    path = root / "acct" / "history.jsonl"
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


# ---------------------------------------------------------------------------
# Fees
# ---------------------------------------------------------------------------


class TestFees:
    def test_flat_fee_under_2000(self) -> None:
        assert FeeModel().fee(1_999.99) == 2.0

    def test_15_bps_from_2000(self) -> None:
        assert FeeModel().fee(2_000) == 3.0
        assert FeeModel().fee(100_000) == 150.0

    def test_buys_and_sells_both_pay_fees(self, broker: PaperBroker) -> None:
        broker.place_order("COMI", 10, OperationType.BUY)  # 1,000 EGP: flat 2
        assert _cash(broker) == 100_000 - 1_000 - 2
        assert broker.positions()[0].average_price == pytest.approx(100.2)  # fees in avg cost
        broker.place_order("COMI", 10, OperationType.SELL)
        assert _cash(broker) == 100_000 - 1_002 + 998
        assert broker.portfolio().realized_profit == pytest.approx(-4.0)

    def test_large_buy_pays_15_bps(self, broker: PaperBroker) -> None:
        broker.place_order("COMI", 100, OperationType.BUY)  # 10,000 EGP
        assert _cash(broker) == 100_000 - 10_000 - 15


# ---------------------------------------------------------------------------
# Company names from the symbol cache
# ---------------------------------------------------------------------------


def _cached_name(symbol: str, market_id: int) -> str | None:
    return {"HRHO": "EFG Hermes Holding"}.get(symbol) if market_id == 1 else None


class TestNames:
    def test_an_order_priced_without_a_name_stores_the_cached_name(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        market.prices["HRHO"] = market.prices["HRHO"].model_copy(update={"name": None})
        broker = make_broker(tmp_path, clock, market, name_for=_cached_name)
        order = broker.place_order("HRHO", 1, OperationType.BUY)
        state = json.loads((tmp_path / "acct" / "state.json").read_text("utf-8"))
        assert state["orders"][str(order.order_id)]["name"] == "EFG Hermes Holding"
        assert [(p.symbol, p.name) for p in broker.positions()] == [("HRHO", "EFG Hermes Holding")]

    def test_a_saved_position_without_a_name_is_backfilled_on_read(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        market.prices["HRHO"] = market.prices["HRHO"].model_copy(update={"name": None})
        make_broker(tmp_path, clock, market).place_order("HRHO", 1, OperationType.BUY)
        state_file = tmp_path / "acct" / "state.json"
        assert json.loads(state_file.read_text("utf-8"))["positions"]["102"]["name"] is None

        broker = make_broker(tmp_path, clock, market, name_for=_cached_name)
        assert [p.name for p in broker.positions()] == ["EFG Hermes Holding"]
        saved = json.loads(state_file.read_text("utf-8"))["positions"]["102"]
        assert saved["name"] == "EFG Hermes Holding"


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class TestSession:
    @pytest.mark.parametrize("now", [at(WED, 9, 59), at(WED, 14, 30), at(FRI, 11), at(SAT, 11)])
    def test_market_closed_refused(self, broker: PaperBroker, clock: Clock, now: datetime) -> None:
        clock.now = now
        with pytest.raises(OrderRejected, match="market is closed"):
            broker.place_order("COMI", 1, OperationType.BUY)

    def test_clock_closed_never_calls_the_stream(self) -> None:
        calls: list[float] = []
        session = MarketSession(lambda timeout: calls.append(timeout) or "open")
        assert session.is_open(at(WED, 15)) is False
        assert calls == []

    @pytest.mark.parametrize("status", ["closed", "trade at last"])
    def test_stream_closed_or_trade_at_last_is_closed(self, status: str) -> None:
        assert MarketSession(lambda _t: status).is_open(at(WED, 11)) is False

    def test_stream_status_is_cached_for_5_minutes_with_3_second_timeout(self) -> None:
        calls: list[float] = []

        def provider(timeout: float) -> str:
            calls.append(timeout)
            return "open"

        session = MarketSession(provider)
        assert session.is_open(at(WED, 11)) is True
        assert session.is_open(at(WED, 11, 4)) is True
        assert calls == [3.0]
        session.is_open(at(WED, 11, 5))
        assert calls == [3.0, 3.0]

    def test_unavailable_status_falls_back_to_the_clock_and_logs_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[str] = []
        monkeypatch.setattr(
            session_module._log, "warning", lambda event, **_kw: warnings.append(event)
        )
        session = MarketSession(lambda _t: "unreachable")
        assert session.is_open(at(WED, 11)) is True
        assert session.is_open(at(WED, 12)) is True
        assert warnings == [session_module.FALLBACK_MESSAGE]


# ---------------------------------------------------------------------------
# Stock orders
# ---------------------------------------------------------------------------


class TestStockOrders:
    def test_band_check(self, broker: PaperBroker) -> None:
        with pytest.raises(InvalidOrder, match="exceeds the maximum"):
            broker.place_order("COMI", 1, OperationType.BUY, limit=111.0)
        with pytest.raises(InvalidOrder, match="below the minimum"):
            broker.place_order("COMI", 1, OperationType.BUY, limit=89.0)

    def test_insufficient_cash(self, tmp_path: Path, clock: Clock, market: Market) -> None:
        broker = make_broker(tmp_path, clock, market, cash=1_000.0)
        with pytest.raises(InsufficientFunds, match=r"needs 1,002\.00 EGP"):
            broker.place_order("COMI", 10, OperationType.BUY)

    def test_insufficient_shares(self, broker: PaperBroker) -> None:
        broker.place_order("COMI", 5, OperationType.BUY)
        with pytest.raises(InvalidOrder, match="Not enough shares"):
            broker.place_order("COMI", 6, OperationType.SELL)

    def test_market_order_fills_at_last(self, broker: PaperBroker, market: Market) -> None:
        market.set_last("COMI", 101.5)
        order = broker.place_order("COMI", 5, OperationType.BUY)
        assert order.order_id == -1
        assert order.status_text == "Filled"
        assert order.filled_quantity == 5
        assert order.average_price == 101.5  # type: ignore[attr-defined]

    def test_confirm_false_returns_the_stub(self, broker: PaperBroker) -> None:
        order = broker.place_order("COMI", 5, OperationType.BUY, confirm=False)
        assert order.order_id == -1
        assert order.status_text is None
        assert order.is_market_price is True

    def test_reachable_limit_fills_at_once_at_the_limit(self, broker: PaperBroker) -> None:
        buy = broker.place_order("COMI", 10, OperationType.BUY, limit=101.0)
        assert buy.status_text == "Filled"
        assert buy.average_price == 101.0  # type: ignore[attr-defined]
        sell = broker.place_order("COMI", 10, OperationType.SELL, limit=99.0)
        assert sell.status_text == "Filled"
        assert sell.average_price == 99.0  # type: ignore[attr-defined]

    def test_resting_limit_fills_when_a_later_call_sees_the_price_cross(
        self, broker: PaperBroker, market: Market
    ) -> None:
        order = broker.place_order("COMI", 10, OperationType.BUY, limit=99.0)
        assert order.status_text == "Open"
        assert broker.positions() == []
        assert broker.buying_power("COMI").buying_power == 100_000 - 992  # cash reserved

        market.set_last("COMI", 98.5)
        [position] = broker.positions()  # any call checks resting orders first
        assert position.quantity == 10
        filled = broker.get_order(order.order_id or 0)
        assert filled.status_text == "Filled"
        assert filled.average_price == 99.0  # type: ignore[attr-defined]

    def test_resting_sell_holds_its_shares(self, broker: PaperBroker) -> None:
        broker.place_order("COMI", 10, OperationType.BUY)
        broker.place_order("COMI", 10, OperationType.SELL, limit=105.0)
        assert broker.positions()[0].qty_valid_for_sale == 0
        with pytest.raises(InvalidOrder, match="Not enough shares"):
            broker.place_order("COMI", 1, OperationType.SELL)

    def test_amend_and_cancel(self, broker: PaperBroker, market: Market) -> None:
        order_id = broker.place_order("COMI", 10, OperationType.BUY, limit=95.0).order_id or 0
        assert broker.amend_order(order_id, qty=20, price=96.0) is True
        amended = broker.get_order(order_id)
        assert (amended.quantity, amended.price, amended.status_text) == (20, 96.0, "Open")

        assert broker.cancel_order(order_id) is True
        assert broker.get_order(order_id).status_text == "Cancelled"
        with pytest.raises(InvalidOrder, match="already cancelled"):
            broker.cancel_order(order_id)
        assert _cash(broker) == 100_000

    def test_amend_that_crosses_fills(self, broker: PaperBroker) -> None:
        order_id = broker.place_order("COMI", 10, OperationType.BUY, limit=95.0).order_id or 0
        broker.amend_order(order_id, price=100.0)
        assert broker.get_order(order_id).status_text == "Filled"

    def test_amend_or_cancel_errors(self, broker: PaperBroker) -> None:
        filled = broker.place_order("COMI", 1, OperationType.BUY).order_id or 0
        with pytest.raises(InvalidOrder, match="already filled and cannot be amended"):
            broker.amend_order(filled, qty=2)
        with pytest.raises(InvalidOrder, match="not found"):
            broker.cancel_order(-99)
        with pytest.raises(InvalidOrder, match="not a paper order"):
            broker.cancel_order(54250949)
        with pytest.raises(NotFound):
            broker.get_order(-99)

    def test_order_ids_are_negative_and_unique(self, broker: PaperBroker) -> None:
        ids = [broker.place_order("COMI", 1, OperationType.BUY).order_id for _ in range(3)]
        assert ids == [-1, -2, -3]


# ---------------------------------------------------------------------------
# Expiry
# ---------------------------------------------------------------------------


class TestExpiry:
    def test_day_order_expires_after_the_close(
        self, broker: PaperBroker, clock: Clock, tmp_path: Path
    ) -> None:
        order_id = broker.place_order("COMI", 10, OperationType.BUY, limit=95.0).order_id
        clock.now = at(WED, 14, 29)
        assert broker.list_orders()[0]["Status"] == "Open"
        clock.now = at(WED, 14, 30)
        assert broker.list_orders()[0]["Status"] == "Expired"
        assert _cash(broker) == 100_000
        assert [e["event"] for e in _history(tmp_path)] == ["expiry"]
        assert _history(tmp_path)[0]["order"]["order_id"] == order_id

    def test_day_order_expires_after_a_restart_on_a_later_day(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        order_id = (
            make_broker(tmp_path, clock, market)
            .place_order("COMI", 10, OperationType.BUY, limit=95.0)
            .order_id
        )
        restarted = make_broker(tmp_path, Clock(at(THU, 9)), market)
        assert restarted.get_order(order_id or 0).status_text == "Expired"
        assert [r["Status"] for r in restarted.list_orders()] == ["Expired"]

    def test_trade_at_last_expires_day_orders(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        status = {"value": "open"}
        session = MarketSession(lambda _t: status["value"])
        broker = make_broker(tmp_path, clock, market, session=session)
        order_id = broker.place_order("COMI", 10, OperationType.BUY, limit=95.0).order_id or 0
        status["value"] = "trade at last"
        clock.now = at(WED, 11, 10)  # past the 5 minute status cache
        assert broker.get_order(order_id).status_text == "Expired"

    def test_gtd_order_rests_until_the_close_on_its_date(
        self, broker: PaperBroker, clock: Clock
    ) -> None:
        order_id = (
            broker.place_order(
                "COMI", 10, OperationType.BUY, limit=95.0, expire="gtd", expire_date=at(THU, 0)
            ).order_id
            or 0
        )
        clock.now = at(THU, 11)
        assert broker.get_order(order_id).status_text == "Open"
        clock.now = at(THU, 14, 30)
        assert broker.get_order(order_id).status_text == "Expired"


# ---------------------------------------------------------------------------
# Funds
# ---------------------------------------------------------------------------


class TestFunds:
    def _subscribe(self, broker: PaperBroker, qty: int = 2, price: float = 25.0) -> int:
        order = broker.place_fund_order(FUND_ID, qty, OperationType.BUY, price)
        assert order.status_text == "Pending"
        return order.order_id or 0

    def test_reserves_cash_then_fills_all_units_next_day(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        order_id = self._subscribe(broker)  # 2 units x 25 = 50 reserved (fund list says 24)
        assert broker.buying_power("COMI").buying_power == 100_000 - 50
        assert broker.list_orders()[0]["Status"] == "Pending"
        assert broker.fund_positions() == []

        clock.now = at(THU, 9)
        market.set_nav(25.0)
        [holding] = broker.fund_positions()
        assert (holding.fund_id, holding.quantity, holding.market_price) == (FUND_ID, 2, 25.0)
        assert _cash(broker) == 100_000 - 50
        assert broker.get_order(order_id).status_text == "Filled"

    def test_price_rise_fills_fewer_units_and_releases_the_rest(
        self, broker: PaperBroker, clock: Clock, market: Market, tmp_path: Path
    ) -> None:
        order_id = self._subscribe(broker)
        clock.now = at(THU, 9)
        market.set_nav(26.0)
        order = broker.get_order(order_id)
        assert (order.filled_quantity, order.status_text) == (1, "Partially Filled")
        assert _cash(broker) == 100_000 - 26
        assert _history(tmp_path)[-1]["released"] == 24.0

    def test_price_above_reserved_cash_rejects_and_releases_everything(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        order_id = self._subscribe(broker)
        clock.now = at(THU, 9)
        market.set_nav(51.0)
        order = broker.get_order(order_id)
        assert order.status_text == "Rejected"
        assert _cash(broker) == 100_000
        assert broker.buying_power("COMI").buying_power == 100_000

    def test_fees_reduce_units_when_tight(self) -> None:
        assert FundRules().units_to_buy(2, 25.2, 50.5) == 2
        assert FundRules(fee_bps=100).units_to_buy(2, 25.2, 50.5) == 1

    def test_thursday_evening_forward_order_fills_on_monday(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        # After the cut-off: counts for Sunday; forward, so it fills on Monday at Sunday's NAV.
        clock.now = at(THU, 20)
        order_id = self._subscribe(broker)
        market.set_nav(25.0)
        for day, hour in ((FRI, 12), (SAT, 12), (SUN, 8), (SUN, 15)):
            clock.now = at(day, hour)
            assert broker.get_order(order_id).status_text == "Pending"
        clock.now = at(MON, 8)
        assert broker.get_order(order_id).status_text == "Filled"

    def test_cancel_releases_the_cash(self, broker: PaperBroker) -> None:
        order_id = self._subscribe(broker)
        assert broker.cancel_order(order_id) is True
        assert broker.buying_power("COMI").buying_power == 100_000
        assert broker.get_order(order_id).status_text == "Cancelled"

    def test_pending_order_survives_a_restart_and_fills_later(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        order_id = self._subscribe(make_broker(tmp_path, clock, market))
        market.set_nav(25.0)
        restarted = make_broker(tmp_path, Clock(at(SUN, 10)), market)
        assert restarted.get_order(order_id).status_text == "Filled"
        assert restarted.fund_positions()[0].quantity == 2

    def test_redeem_pays_units_times_price_minus_fees(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        broker = make_broker(tmp_path, clock, market, fund_rules=FundRules(fee_bps=100))
        self._subscribe(broker, qty=10, price=20.0)  # reserves 200 + 2
        clock.now = at(THU, 9)
        market.set_nav(20.0)
        assert _cash(broker) == 100_000 - 202

        broker.place_fund_order(FUND_ID, 10, OperationType.SELL, 30.0)
        with pytest.raises(InvalidOrder, match="Not enough fund units"):
            broker.place_fund_order(FUND_ID, 1, OperationType.SELL, 30.0)
        clock.now = at(SUN, 9)
        market.set_nav(30.0)
        assert _cash(broker) == 100_000 - 202 + 297
        assert broker.fund_positions() == []

    def test_fund_orders_cannot_be_amended(self, broker: PaperBroker) -> None:
        order_id = self._subscribe(broker)
        with pytest.raises(InvalidOrder, match="Amending fund orders is not supported"):
            broker.amend_order(order_id, qty=3)
        with pytest.raises(InvalidOrder, match="Amending fund orders is not supported"):
            broker.amend_fund_order(order_id)

    def test_fund_holdings_show_in_positions_on_market_1(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        self._subscribe(broker)
        clock.now = at(THU, 9)
        market.set_nav(25.0)
        [row] = broker.positions(1)
        assert (row.stock_id, row.is_fund, row.quantity) == (FUND_ID, True, 2)
        assert broker.positions(18) == []


def _fund(nav: float, fund_type: str, currency: str = "EGP", **rows: Any) -> Fund:
    """A fund-list row like the live one (cut-off 11:00 AM, Sunday to Thursday)."""
    return Fund.model_validate(
        {
            "securityID": FUND_ID,
            "securityName": f"{fund_type} Fund",
            "fundType": fund_type,
            "price": nav,
            "currencyShortName": currency,
            "cutOffTime": "11:00 AM",
            "subscriptionsDays": ["S", "M", "T", "W", "Th"],
            "redemptionsDays": ["S", "M", "T", "W", "Th"],
            **rows,
        }
    )


class TestFundTimingFromFundRules:
    """Paper fund fills follow fund_rules, read from the fund's own fund-list row."""

    def _set(self, market: Market, fund: Fund) -> None:
        market.funds = [fund]

    def test_money_market_before_cut_off_fills_at_once(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        self._set(market, _fund(24.0, "Money Market"))
        clock.now = at(WED, 10, 59)
        order = broker.place_fund_order(FUND_ID, 2, OperationType.BUY, 25.0)
        assert (order.status_text, order.filled_quantity, order.average_price) == (
            "Filled",
            2,
            24.0,
        )
        assert _cash(broker) == 100_000 - 48

    def test_money_market_after_cut_off_fills_on_the_next_business_day(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        self._set(market, _fund(24.0, "Money Market"))
        clock.now = at(WED, 11)  # at the cut-off counts as after it
        order_id = broker.place_fund_order(FUND_ID, 2, OperationType.BUY, 25.0).order_id
        assert broker.get_order(order_id or 0).status_text == "Pending"
        self._set(market, _fund(24.5, "Money Market"))
        clock.now = at(THU, 8)
        order = broker.get_order(order_id or 0)
        assert (order.status_text, order.average_price) == ("Filled", 24.5)

    @pytest.mark.parametrize("fund_type", ["Equity", "Commodities"])
    def test_forward_fund_fills_the_business_day_after_the_order_day(
        self, broker: PaperBroker, clock: Clock, market: Market, fund_type: str
    ) -> None:
        self._set(market, _fund(24.0, fund_type))
        clock.now = at(WED, 10)  # before the cut-off: the order day is Wednesday
        order_id = broker.place_fund_order(FUND_ID, 2, OperationType.BUY, 25.0).order_id or 0
        clock.now = at(WED, 16)
        assert broker.get_order(order_id).status_text == "Pending"
        # Thursday's first call sees Wednesday's end-of-day NAV in the fund list.
        self._set(market, _fund(24.8, fund_type))
        clock.now = at(THU, 9)
        order = broker.get_order(order_id)
        assert (order.status_text, order.average_price) == ("Filled", 24.8)

    def test_gold_fund_uses_its_own_days(
        self, broker: PaperBroker, clock: Clock, market: Market
    ) -> None:
        # The live gold fund lists M, T, W, Th and S (Sunday).
        days = ["M", "T", "W", "Th", "S"]
        self._set(
            market,
            _fund(24.0, "Commodities", subscriptionsDays=days, redemptionsDays=days),
        )
        clock.now = at(THU, 12)  # after the cut-off: order day Sunday, fills Monday
        order_id = broker.place_fund_order(FUND_ID, 1, OperationType.BUY, 25.0).order_id or 0
        clock.now = at(SUN, 15)
        assert broker.get_order(order_id).status_text == "Pending"
        clock.now = at(MON, 9)
        assert broker.get_order(order_id).status_text == "Filled"

    def test_usd_fund_is_refused(self, broker: PaperBroker, market: Market, tmp_path: Path) -> None:
        self._set(market, _fund(10.0, "Fixed income", currency="USD"))
        with pytest.raises(
            InvalidOrder, match=r"USD funds are not supported in paper trading yet\."
        ):
            broker.place_fund_order(FUND_ID, 1, OperationType.BUY, 10.0)
        assert broker.list_orders() == []
        assert _cash(broker) == 100_000

    def test_fund_not_in_the_list_is_refused(self, broker: PaperBroker, market: Market) -> None:
        market.funds = []
        with pytest.raises(InvalidOrder, match="not in the fund list"):
            broker.place_fund_order(FUND_ID, 1, OperationType.BUY, 10.0)


# ---------------------------------------------------------------------------
# Store and reset
# ---------------------------------------------------------------------------


class TestStoreAndReset:
    def test_state_survives_a_new_broker(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        make_broker(tmp_path, clock, market).place_order("COMI", 10, OperationType.BUY)
        again = make_broker(tmp_path, clock, market, cash=1.0)
        assert again.positions()[0].quantity == 10
        assert again.portfolio().total_cash == 100_000 - 1_002

    def test_reset_backs_up_and_starts_fresh(
        self, broker: PaperBroker, tmp_path: Path, clock: Clock
    ) -> None:
        broker.place_order("COMI", 10, OperationType.BUY)
        summary = broker.reset(5_000)
        assert summary.total_cash == 5_000
        assert broker.positions() == []
        [backup] = (tmp_path / "acct").glob("state-*.json")
        assert json.loads(backup.read_text("utf-8"))["cash"] == 100_000 - 1_002
        assert _history(tmp_path)[-1]["event"] == "reset"
        assert broker.place_order("COMI", 1, OperationType.BUY).order_id == -2

    def test_reset_rejects_bad_cash(self, broker: PaperBroker) -> None:
        with pytest.raises(ValueError, match="positive"):
            broker.reset(0)

    def test_history_keeps_90_days(self, tmp_path: Path, clock: Clock, market: Market) -> None:
        folder = tmp_path / "acct"
        folder.mkdir()
        old = {"time": (clock.now - timedelta(days=91)).isoformat(), "event": "reset"}
        recent = {"time": (clock.now - timedelta(days=89)).isoformat(), "event": "reset"}
        (folder / "history.jsonl").write_text(
            json.dumps(old) + "\n" + json.dumps(recent) + "\n", "utf-8"
        )
        make_broker(tmp_path, clock, market)
        assert _history(tmp_path) == [recent]

    def test_folder_name_is_cleaned(self, tmp_path: Path) -> None:
        assert PaperStore("../evil id", root=tmp_path).directory == tmp_path / "_evil_id"


# ---------------------------------------------------------------------------
# One paper account used by several programs (one broker per program)
# ---------------------------------------------------------------------------

_WORKER = """
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from younit.enums import OperationType
from younit.models.market_data import LivePrice
from younit.paper.broker import PaperBroker
from younit.paper.session import MarketSession
from younit.paper.store import PaperStore

root, orders = Path(sys.argv[1]), int(sys.argv[2])
price = LivePrice(
    stock_id=101, symbol="COMI", last=100.0, min_price=90.0, max_price=110.0, market_id=1,
    source="stream",
)
broker = PaperBroker(
    store=PaperStore("acct", root=root),
    initial_cash=100_000.0,
    resolve=lambda symbol, market_id: (1, 101),
    live_prices=lambda keys: {key: price for key in keys},
    list_funds=lambda: [],
    session=MarketSession(),
    clock=lambda: datetime(2026, 11, 18, 11, tzinfo=ZoneInfo("Africa/Cairo")),
)
for _ in range(orders):
    print(broker.place_order("COMI", 1, OperationType.BUY).order_id, flush=True)
"""


class TestSharedAccount:
    def test_alternating_orders_all_survive_with_correct_cash_and_positions(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        a = make_broker(tmp_path, clock, market)
        b = make_broker(tmp_path, clock, market)
        a.place_order("COMI", 10, OperationType.BUY)  # 1,000 + 2 fee
        b.place_order("HRHO", 5, OperationType.BUY)  # 500 + 2 fee
        a.place_order("COMI", 1, OperationType.BUY, limit=95.0)  # rests, reserves 97
        b.place_order("HRHO", 2, OperationType.SELL, limit=105.0)  # rests

        for broker in (a, b):
            held = {p.symbol: p.quantity for p in broker.positions()}
            assert held == {"COMI": 10, "HRHO": 5}
            assert broker.portfolio().total_cash == 100_000 - 1_002 - 502
            assert {row["OrderId"] for row in broker.list_orders()} >= {-3, -4}
            assert broker.get_order(-3).status_text == "Open"
            assert broker.get_order(-4).status_text == "Open"
            assert broker.buying_power("COMI").buying_power == pytest.approx(
                100_000 - 1_002 - 502 - 97
            )

    def test_order_ids_are_unique_and_consecutive_across_brokers(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        a = make_broker(tmp_path, clock, market)
        b = make_broker(tmp_path, clock, market)
        ids = [
            (a if i % 2 == 0 else b).place_order("COMI", 1, OperationType.BUY).order_id
            for i in range(6)
        ]
        assert ids == [-1, -2, -3, -4, -5, -6]
        for order_id in ids:
            assert a.get_order(order_id).order_id == order_id
            assert b.get_order(order_id).order_id == order_id

    def test_cancel_by_one_broker_is_seen_by_the_other(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        a = make_broker(tmp_path, clock, market)
        b = make_broker(tmp_path, clock, market)
        order_id = a.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        assert b.cancel_order(order_id) is True
        assert a.get_order(order_id).status_text == "Cancelled"
        assert b.get_order(order_id).status_text == "Cancelled"
        with pytest.raises(InvalidOrder, match="already cancelled"):
            a.cancel_order(order_id)
        assert a.portfolio().total_cash == 100_000

    def test_reset_keeps_order_ids_placed_by_another_broker(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        a = make_broker(tmp_path, clock, market)
        b = make_broker(tmp_path, clock, market)
        b.place_order("COMI", 1, OperationType.BUY)
        b.place_order("COMI", 1, OperationType.BUY)
        a.reset(5_000)
        assert b.portfolio().total_cash == 5_000
        assert b.place_order("COMI", 1, OperationType.BUY).order_id == -3

    def test_busy_account_raises_a_clear_error(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        broker = PaperBroker(
            store=PaperStore("acct", root=tmp_path, lock_timeout=0.2),
            initial_cash=100_000.0,
            resolve=market.resolve,
            live_prices=market.live_prices,
            list_funds=market.list_funds,
            session=MarketSession(),
            clock=clock,
        )
        other_program = PaperStore("acct", root=tmp_path)
        with other_program.locked(), pytest.raises(PaperAccountBusy) as exc_info:
            broker.portfolio()
        assert str(exc_info.value) == (
            "The paper account is busy in another program (waited 0.2 s). Try again."
        )

    def test_two_real_processes_share_the_account(self, tmp_path: Path) -> None:
        script = tmp_path / "worker.py"
        script.write_text(_WORKER, "utf-8")
        per_process = 10
        workers = [
            subprocess.Popen(  # noqa: S603 - fixed argv: this interpreter running a test worker
                [sys.executable, str(script), str(tmp_path), str(per_process)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        ids: list[int] = []
        for worker in workers:
            out, err = worker.communicate(timeout=120)
            assert worker.returncode == 0, err
            ids += [int(line) for line in out.split()]

        assert sorted(ids, reverse=True) == list(range(-1, -2 * per_process - 1, -1))
        state = json.loads((tmp_path / "acct" / "state.json").read_text("utf-8"))
        assert state["positions"]["101"]["quantity"] == 2 * per_process
        assert state["cash"] == pytest.approx(100_000 - 2 * per_process * 102)
        assert state["next_order_id"] == -2 * per_process - 1


class TestPricesOutsideTheLock:
    def test_portfolio_fetches_all_held_prices_together_before_the_lock(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        broker = make_broker(tmp_path, clock, market)
        market.watch_store = broker._store
        symbols = ["COMI", "HRHO", "ETEL", "SWDY", "ABUK"]
        for symbol in symbols:
            broker.place_order(symbol, 1, OperationType.BUY)
        for symbol in symbols:
            market.set_last(symbol, 120.0)
        market.fetches.clear()

        summary = broker.portfolio()

        assert market.fetches == [sorted((s, 1) for s in symbols)]  # one fetch, all five
        assert market.fetched_under_lock is False
        assert summary.total_stocks == 5 * 120.0

    def test_order_filled_elsewhere_after_the_fetch_is_not_filled_again(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        market_a = Market()
        a = make_broker(tmp_path, clock, market_a)
        b = make_broker(tmp_path, clock, Market())
        order_id = a.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        market_a.set_last("COMI", 94.0)
        # Another program fills the order after A fetched its price, before A locks.
        market_a.before_fetch = lambda: b.on_price("COMI", 1, 94.0)

        a.list_orders()

        assert market_a.before_fetch is None  # the other program ran between fetch and lock
        assert len(_fills(tmp_path)) == 1
        assert a.get_order(order_id or 0).status_text == "Filled"
        assert a.positions()[0].quantity == 1
        assert a.portfolio().total_cash == 100_000 - 95 - 2

    def test_two_calls_in_a_row_fetch_once(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        mono = Mono()
        broker = PaperBroker(
            store=PaperStore("acct", root=tmp_path),
            initial_cash=100_000.0,
            resolve=market.resolve,
            live_prices=market.live_prices,
            list_funds=market.list_funds,
            session=MarketSession(),
            clock=clock,
            monotonic=mono,
        )
        broker.place_order("COMI", 1, OperationType.BUY, limit=95.0)
        mono.value += 5
        market.fetches.clear()

        broker.list_orders()
        mono.value += 1
        broker.portfolio()
        assert market.fetches == [[("COMI", 1)]]

        mono.value += 2.5
        broker.list_orders()
        assert len(market.fetches) == 2


# ---------------------------------------------------------------------------
# Paper engine (fake stream, fake clocks)
# ---------------------------------------------------------------------------


class FakeStream:
    """Stand-in for the quote stream: one callback per stock ID."""

    def __init__(self) -> None:
        self.subs: dict[int, tuple[object, Callable[[float], None]]] = {}
        self.connected = True
        self.resets = 0
        self.fail = False

    def subscribe(self, stock_id: int, on_last: Callable[[float], None]) -> object:
        if self.fail:
            raise ConnectionError("stream down")
        handle = object()
        self.subs[stock_id] = (handle, on_last)
        return handle

    def unsubscribe(self, handle: object) -> None:
        self.subs = {k: v for k, v in self.subs.items() if v[0] is not handle}

    def is_connected(self) -> bool:
        return self.connected

    def reset(self) -> None:
        self.resets += 1
        self.subs.clear()
        self.connected = True

    def push(self, stock_id: int, last: float) -> None:
        self.subs[stock_id][1](last)


class Mono:
    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value


def make_engine(
    broker: PaperBroker, stream: FakeStream, mono: Mono, lines: list[str]
) -> PaperEngine:
    return PaperEngine(broker, stream, account="acct", out=lines.append, monotonic=mono)


def _fills(root: Path) -> list[dict[str, Any]]:
    if not (root / "acct" / "history.jsonl").is_file():
        return []
    return [e for e in _history(root) if e["event"] == "fill"]


class TestRestingOrderNotice:
    @pytest.fixture
    def logged(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
        lines: list[tuple[str, str]] = []
        for level in ("info", "warning"):
            monkeypatch.setattr(
                broker_module._log,
                level,
                lambda event, _level=level, **_kw: lines.append((_level, event)),
            )
        return lines

    def test_one_warning_for_several_resting_orders(
        self, broker: PaperBroker, logged: list[tuple[str, str]]
    ) -> None:
        broker.place_order("COMI", 1, OperationType.BUY, limit=95.0)
        broker.place_order("HRHO", 1, OperationType.BUY, limit=95.0)
        broker.place_fund_order(FUND_ID, 1, OperationType.BUY, 24.0)
        assert logged == [("warning", broker_module.RESTING_ORDER_MESSAGE)]

    def test_warning_names_both_ways_to_start_the_engine(self) -> None:
        message = broker_module.RESTING_ORDER_MESSAGE
        assert "(or `uv run python -m younit.paper`) in another terminal" in message

    def test_pending_fund_order_warns_on_its_own(
        self, broker: PaperBroker, logged: list[tuple[str, str]]
    ) -> None:
        assert broker.place_fund_order(FUND_ID, 1, OperationType.BUY, 24.0).status_text == "Pending"
        assert logged == [("warning", broker_module.RESTING_ORDER_MESSAGE)]

    def test_no_message_for_orders_that_fill_at_once(
        self, broker: PaperBroker, logged: list[tuple[str, str]]
    ) -> None:
        broker.place_order("COMI", 1, OperationType.BUY)  # market order
        broker.place_order("COMI", 1, OperationType.BUY, limit=101.0)  # reachable limit
        assert logged == []


class TestPaperEngine:
    def test_a_cross_fills_once_never_twice_without_a_price_lookup(
        self, broker: PaperBroker, tmp_path: Path
    ) -> None:
        order_id = broker.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(broker, stream, mono, lines)
        engine.start()
        assert set(stream.subs) == {101}
        assert "1 open orders, watching 1 symbols" in lines[0]

        def no_lookup(keys: list[tuple[str, int]]) -> dict[tuple[str, int], LivePrice]:
            raise AssertionError("on_price must not look up a price")

        broker._live_prices_fn = no_lookup
        stream.push(101, 96.0)  # no cross
        stream.push(101, 94.0)
        stream.push(101, 93.0)
        engine.step()

        filled = [line for line in lines if "Filled" in line]
        assert len(filled) == 1
        assert f"Filled {order_id}: Buy 1 COMI at 95.00 EGP" in filled[0]
        assert len(_fills(tmp_path)) == 1
        assert broker.get_order(order_id).status_text == "Filled"
        assert broker.positions()[0].quantity == 1
        engine.stop()

    def test_no_fill_while_the_market_is_closed(
        self, broker: PaperBroker, clock: Clock, tmp_path: Path
    ) -> None:
        order_id = broker.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(broker, stream, mono, lines)
        engine.start()
        assert set(stream.subs) == {101}

        clock.now = at(WED, 14, 31)
        stream.push(101, 90.0)  # arrives after the close
        mono.value += 10
        engine.step()

        assert stream.subs == {}
        assert broker.on_price("COMI", 1, 90.0) == []
        assert _fills(tmp_path) == []
        assert not any("Filled" in line for line in lines)

        mono.value += 20  # the 30 s sync is due: the DAY order expires after the close
        engine.step()
        assert f"Expired {order_id}: Buy 1 COMI at 95.00 EGP" in lines[-1]
        assert broker.get_order(order_id).status_text == "Expired"
        engine.stop()

    def test_run_stops_cleanly_and_releases_the_engine_lock(self, broker: PaperBroker) -> None:
        stop = threading.Event()
        lines: list[str] = []
        engine = PaperEngine(broker, FakeStream(), account="acct", out=lines.append)
        worker = threading.Thread(target=engine.run, args=(stop,))
        worker.start()
        try:
            for _ in range(100):
                if lines:
                    break
                time.sleep(0.05)
            assert lines and lines[0].startswith("Paper engine running")
        finally:
            stop.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert lines[-1] == "Paper engine stopped."
        again = PaperEngine(broker, FakeStream(), account="acct", out=lines.append)
        again.start()
        again.stop()

    def test_subscriptions_follow_open_orders(self, broker: PaperBroker) -> None:
        comi = broker.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(broker, stream, mono, lines)
        engine.start()
        assert set(stream.subs) == {101}

        broker.place_order("HRHO", 1, OperationType.BUY, limit=95.0)
        engine.step()  # refresh not due yet
        assert set(stream.subs) == {101}
        mono.value += 10
        engine.step()
        assert set(stream.subs) == {101, 102}
        assert engine.watched_symbols == ["COMI", "HRHO"]

        broker.cancel_order(comi)
        mono.value += 10
        engine.step()
        assert set(stream.subs) == {102}

        engine.stop()
        assert stream.subs == {}

    def test_a_second_engine_refuses_to_start(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        first = make_engine(make_broker(tmp_path, clock, market), FakeStream(), Mono(), [])
        second = make_engine(make_broker(tmp_path, clock, market), FakeStream(), Mono(), [])
        first.start()
        with pytest.raises(EngineAlreadyRunning, match="A paper engine is already running"):
            second.start()
        first.stop()
        second.start()
        second.stop()

    def test_order_from_another_broker_is_picked_up_and_filled(
        self, tmp_path: Path, clock: Clock, market: Market
    ) -> None:
        engine_broker = make_broker(tmp_path, clock, market)
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(engine_broker, stream, mono, lines)
        engine.start()
        assert stream.subs == {}

        script = make_broker(tmp_path, clock, market)
        order_id = script.place_order("COMI", 2, OperationType.BUY, limit=95.0).order_id
        stream_before_refresh = set(stream.subs)
        mono.value += 10
        engine.step()
        assert stream_before_refresh == set()
        assert set(stream.subs) == {101}

        stream.push(101, 95.0)
        engine.step()

        assert f"Filled {order_id}: Buy 2 COMI at 95.00 EGP" in lines[-1]
        assert script.get_order(order_id).status_text == "Filled"
        assert script.positions()[0].quantity == 2
        assert script.portfolio().total_cash == 100_000 - 190 - 2
        engine.stop()

    def test_reconnects_and_resubscribes_after_a_disconnect(self, broker: PaperBroker) -> None:
        broker.place_order("COMI", 1, OperationType.BUY, limit=95.0)
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(broker, stream, mono, lines)
        engine.start()

        stream.connected = False
        mono.value += 10
        engine.step()

        assert stream.resets == 1
        assert set(stream.subs) == {101}
        assert any("disconnected" in line for line in lines)
        assert any("reconnected" in line for line in lines)
        engine.stop()

    def test_30s_sync_checks_the_live_price_only_while_the_stream_is_down(
        self, broker: PaperBroker, market: Market
    ) -> None:
        order_id = broker.place_order("COMI", 1, OperationType.BUY, limit=95.0).order_id
        market.fetches.clear()
        stream, mono, lines = FakeStream(), Mono(), []
        engine = make_engine(broker, stream, mono, lines)
        engine.start()
        market.set_last("COMI", 94.0)  # crossed, but not streamed
        mono.value += 30  # refresh and 30 s sync due, stream connected
        engine.step()
        assert market.fetches == []
        state = json.loads(broker.account_dir.joinpath("state.json").read_text("utf-8"))
        assert state["orders"][str(order_id)]["status"] == "Open"  # read without an SDK call

        stream.connected = False
        stream.fail = True  # stays down: resubscribing fails
        mono.value += 30
        engine.step()
        assert market.fetches == [[("COMI", 1)]]
        assert f"Filled {order_id}: Buy 1 COMI at 95.00 EGP" in lines[-1]
        engine.stop()

    def test_command_refuses_to_start_in_live_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        respx_mock: respx.MockRouter,
    ) -> None:
        monkeypatch.chdir(tmp_path)  # no repo .env
        monkeypatch.setattr(_state, "state_dir", lambda: tmp_path)
        monkeypatch.setenv("TRADING_ID", conf.FAKE_TRADING_ID)
        monkeypatch.setenv("API_KEY", conf.FAKE_API_KEY)
        monkeypatch.setenv("EFG_PAPER_TRADING", "false")

        assert engine_main([]) == 2
        assert "Paper trading is off" in capsys.readouterr().err
        assert not respx_mock.calls
        assert not (tmp_path / "paper").exists()

    def test_python_m_younit_paper_refuses_to_start_in_live_mode(self, tmp_path: Path) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("EFG_", "TRADING_ID", "API_KEY"))
        }
        env.update(
            TRADING_ID=conf.FAKE_TRADING_ID,
            API_KEY=conf.FAKE_API_KEY,
            EFG_PAPER_TRADING="false",
            LOCALAPPDATA=str(tmp_path),  # state folder on Windows
            HOME=str(tmp_path),  # state folder elsewhere
        )
        result = subprocess.run(
            [sys.executable, "-m", "younit.paper"],
            cwd=tmp_path,  # no repo .env
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 2, result.stderr
        assert "Paper trading is off" in result.stderr
        assert not (tmp_path / "younit" / "paper").exists()
        assert not (tmp_path / ".younit" / "paper").exists()


# ---------------------------------------------------------------------------
# HTTP guard
# ---------------------------------------------------------------------------

ORDER_REQUESTS = [
    ("POST", "/api/v1/orders/normal"),
    ("PATCH", "/api/v1/orders/normal/123"),
    ("POST", "/api/v1/orders/normal/123/cancel"),
    ("POST", "/api/v1/orders/fund"),
    ("PATCH", "/api/v1/orders/fund/123"),
    ("POST", "/api/v1/orders/fund/123/cancel"),
]


def _paper_settings(**kwargs: Any) -> Settings:
    return Settings(trading_id=conf.FAKE_TRADING_ID, api_key=conf.FAKE_API_KEY, **kwargs)


class TestGuard:
    @pytest.mark.parametrize(("method", "path"), ORDER_REQUESTS)
    @pytest.mark.parametrize("prefix", ["", "/gateway"])
    def test_refuses_the_six_order_paths(
        self, respx_mock: respx.MockRouter, method: str, path: str, prefix: str
    ) -> None:
        route = respx_mock.route().respond(200, json={})
        http = build_httpx_client(_paper_settings(paper_trading=True))
        with pytest.raises(PaperTradingGuardError, match="refused and not sent"):
            http.request(method, f"{conf.FAKE_BASE_URL}{prefix}{path}", json={})
        assert not route.called

    def test_other_paths_pass(self, respx_mock: respx.MockRouter) -> None:
        route = respx_mock.get(f"{conf.FAKE_BASE_URL}/api/v1/orders/123/info").respond(200)
        http = build_httpx_client(_paper_settings(paper_trading=True))
        assert http.get(f"{conf.FAKE_BASE_URL}/api/v1/orders/123/info").status_code == 200
        assert route.called

    def test_live_mode_has_no_guard(self) -> None:
        assert not isinstance(build_httpx_client(_paper_settings()), PaperGuardClient)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettings:
    def test_env_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EFG_PAPER_TRADING", "true")
        monkeypatch.setenv("EFG_PAPER_CASH", "250000")
        settings = _paper_settings()
        assert (settings.paper_trading, settings.paper_cash) == (True, 250_000.0)

    def test_defaults(self) -> None:
        settings = _paper_settings()
        assert (settings.paper_trading, settings.paper_cash) == (False, 500_000.0)


# ---------------------------------------------------------------------------
# Client hooks
# ---------------------------------------------------------------------------

RAW_STOCKS = [{"stockId": 101, "symbol": "COMI", "reuterCode": "COMI.CA", "marketId": 1}]
TRADING_INFO = {
    "data": {
        "securityID": 101,
        "securityName": "Commercial International Bank",
        "price": 100.0,
        "minPrice": 90.0,
        "maxPrice": 110.0,
        "marketID": 1,
    }
}


class ExplodingSigner:
    """Fails the test if paper mode ever touches the signer."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"signer.{name} used in paper mode")


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "younit-state"
    path.mkdir()
    monkeypatch.setattr(_state, "state_dir", lambda: path)
    return path


@pytest.fixture
def live_routes(respx_mock: respx.MockRouter) -> respx.MockRouter:
    base = conf.FAKE_BASE_URL
    respx_mock.post(conf.TOKEN_URL).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
    respx_mock.get(f"{base}/api/stocks/market/1").respond(200, json=RAW_STOCKS)
    respx_mock.get(f"{base}/api/stocks/market/18").respond(200, json=[])
    respx_mock.get(f"{base}/api/stocks/stock-trading-info/1/101").respond(200, json=TRADING_INFO)
    respx_mock.get(f"{base}/api/Funds/1").respond(
        200, json={"data": [{"securityID": FUND_ID, "securityName": "Gold Fund", "price": 24.0}]}
    )
    return respx_mock


STREAM_COMI = {
    "m_SymbolID": "101",
    "m_ShortName": "COMI",
    "m_StockName": "Commercial International Bank",
    "m_LastTradePrice": "100",
    "m_MinPrice": "90",
    "m_MaxPrice": "110",
    "m_ReferencePrice": "99",
}


def stream_prices(client: Client, raw_by_item: dict[str, dict[str, str | None]]) -> None:
    """Fake the live feed: each SymbolStatistics subscription gets one update at once."""

    def subscribe_raw(mode: str, item: str, fields: list[str], on_update: Any, **_kw: Any) -> Any:
        if item in raw_by_item:
            on_update(dict(raw_by_item[item]))
        return Subscription(stream_type="SymbolStatistics", item=item, on_update=on_update)

    client.streaming.is_connected = lambda: True  # type: ignore[method-assign]
    client.streaming.subscribe_raw = subscribe_raw  # type: ignore[method-assign]


def make_client(clock: Clock) -> Client:
    client = Client(
        trading_id=conf.FAKE_TRADING_ID,
        api_key=conf.FAKE_API_KEY,
        lazy_auth=True,
        lazy_symbols=True,
        paper_trading=True,
        _base_url_override=conf.FAKE_BASE_URL,
        _signer=ExplodingSigner(),  # type: ignore[arg-type]
    )
    broker = client._paper
    assert broker is not None
    broker._session = MarketSession()  # clock rules only: no market status stream in tests
    broker._clock = clock
    stream_prices(client, {"sy101": STREAM_COMI})
    return client


@pytest.mark.usefixtures("state_dir", "live_routes")
class TestClientPaperMode:
    def test_market_fill_uses_the_live_price_not_the_rest_quote(
        self, clock: Clock, live_routes: respx.MockRouter
    ) -> None:
        client = make_client(clock)
        stream_prices(client, {"sy101": {**STREAM_COMI, "m_LastTradePrice": "102"}})
        order = client.buy_market("COMI", 10)  # REST quote says 100 (previous close)
        assert client.get_order(order.order_id or 0).average_price == 102.0  # type: ignore[attr-defined]
        assert client.portfolio().total_cash == 500_000 - 1_020 - 2
        assert not any("stock-trading-info" in str(c.request.url) for c in live_routes.calls)

    def test_band_check_uses_the_streams_min_and_max(self, clock: Clock) -> None:
        client = make_client(clock)
        stream_prices(client, {"sy101": {**STREAM_COMI, "m_MinPrice": "95", "m_MaxPrice": "105"}})
        with pytest.raises(InvalidOrder, match=r"maximum allowed price 105\.0"):
            client.buy_limit("COMI", 1, 106.0)  # inside the REST band (90-110)
        with pytest.raises(InvalidOrder, match=r"minimum allowed price 95\.0"):
            client.buy_limit("COMI", 1, 94.0)
        assert client.buy_limit("COMI", 1, 105.0).status_text == "Filled"

    def test_reads_return_live_models_with_paper_data(self, clock: Clock) -> None:
        client = make_client(clock)
        assert client.paper_trading is True
        order = client.buy_market("COMI", 10)
        assert isinstance(order, Order)
        assert (order.order_id, order.status_text) == (-1, "Filled")

        summary = client.portfolio()
        assert isinstance(summary, PortfolioSummary)
        assert summary.total_cash == 500_000 - 1_002

        [position] = client.positions()
        assert isinstance(position, Position)
        assert (position.symbol, position.quantity, position.market_price) == ("COMI", 10, 100.0)
        assert client.position("COMI") == position

        bp = client.buying_power("COMI")
        assert isinstance(bp, BuyingPower)
        assert (bp.profile_id, bp.certificates_quantity_held) == (-1, 10)
        assert client.profile_id == -1

        [row] = client.list_orders()
        assert (row["OrderId"], row["Status"], row["ExecutedQty"]) == (-1, "Filled", 10)
        assert isinstance(client.get_order(-1), Order)
        [entry] = client.order_history()
        assert isinstance(entry, OrderHistoryEntry)
        assert (entry.order_id, entry.status, entry.transaction_type) == (-1, "Filled", "Buy")

        assert client.fund_positions() == []
        client.buy_fund(FUND_ID, 2, 25.0)
        clock.now = at(THU, 9)
        [fund] = client.fund_positions()
        assert isinstance(fund, FundPosition)
        assert client.fund_position(FUND_ID) == fund
        stocks, funds = client.positions_split()
        assert [p.stock_id for p in stocks] == [101]
        assert [p.stock_id for p in funds] == [FUND_ID]

    def test_order_methods_never_sign_or_send(
        self, clock: Clock, live_routes: respx.MockRouter
    ) -> None:
        client = make_client(clock)
        client.buy_limit("COMI", 10, 101.0)
        client.sell_limit("COMI", 5, 105.0)
        resting = client.buy("COMI", 1, limit=95.0).order_id or 0
        assert client.amend_order(resting, price=96.0) is True
        assert client.cancel_order(resting) is True
        client.sell_market("COMI", 5, settlement="t0")
        fund_order = client.buy_fund(FUND_ID, 1, 24.0).order_id or 0
        assert client.cancel_fund_order(fund_order) is True
        with pytest.raises(InvalidOrder):
            client.amend_fund_order(fund_order, qty=2)
        assert not any("/api/v1/orders" in str(c.request.url) for c in live_routes.calls)
        assert not any("/devices" in str(c.request.url) for c in live_routes.calls)

    def test_guard_refuses_a_raw_order_request(self, clock: Clock) -> None:
        client = make_client(clock)
        with pytest.raises(PaperTradingGuardError):
            client._http.post(f"{conf.FAKE_BASE_URL}/api/v1/orders/normal", json={})

    def test_state_survives_a_new_client(self, clock: Clock) -> None:
        make_client(clock).buy_market("COMI", 10)
        assert make_client(clock).positions()[0].quantity == 10

    def test_subscribe_orders_receives_paper_updates(self, clock: Clock) -> None:
        client = make_client(clock)
        received: list[OrderUpdate] = []
        sub = client.streaming.subscribe_orders(on_update=received.append)
        order_id = client.buy_limit("COMI", 1, 95.0).order_id or 0
        client.cancel_order(order_id)
        assert all(isinstance(u, OrderUpdate) for u in received)
        assert [(u.command, u.order_number, u.status_ui) for u in received] == [
            ("ADD", "-1", "Open"),
            ("UPDATE", "-1", "Cancelled"),
        ]
        assert received[0].profile_id == -1
        client.streaming.unsubscribe(sub)
        client.buy_market("COMI", 1)
        assert len(received) == 2
        assert client.streaming._ls_client is None  # no stream connection

    def test_subscribe_sends_open_orders_first(self, clock: Clock) -> None:
        client = make_client(clock)
        client.buy_limit("COMI", 1, 95.0)
        received: list[OrderUpdate] = []
        client.streaming.subscribe_orders(on_update=received.append)
        assert [(u.command, u.status_ui) for u in received] == [("ADD", "Open")]

    def test_paper_reset(self, clock: Clock, state_dir: Path) -> None:
        client = make_client(clock)
        client.buy_market("COMI", 10)
        assert client.paper_reset(cash=1_000).total_cash == 1_000
        assert client.positions() == []
        folder = state_dir / "paper" / conf.FAKE_TRADING_ID
        assert len(list(folder.glob("state-*.json"))) == 1


def test_paper_reset_needs_paper_mode() -> None:
    client = Client(
        trading_id=conf.FAKE_TRADING_ID,
        api_key=conf.FAKE_API_KEY,
        lazy_auth=True,
        lazy_symbols=True,
        _base_url_override=conf.FAKE_BASE_URL,
    )
    assert client.paper_trading is False
    with pytest.raises(ConfigError, match="only available with paper trading on"):
        client.paper_reset()
