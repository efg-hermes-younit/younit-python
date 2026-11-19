"""fund_rules: valuation, order days and cut-off read from each fund's fund-list row."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import structlog
import structlog.testing

from younit import fund_rules
from younit.fund_rules import Valuation, effective_order_day, next_business_day, rules_for
from younit.models.funds import Fund

CAIRO = ZoneInfo("Africa/Cairo")
# November 2026: 18 Wednesday, 19 Thursday, 20 Friday, 21 Saturday, 22 Sunday, 23 Monday.
WED, THU, FRI, SAT, SUN, MON = (date(2026, 11, d) for d in (18, 19, 20, 21, 22, 23))
SUN_THU = ["S", "M", "T", "W", "Th"]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=CAIRO)


def row(fund_id: int, name: str, fund_type: str | None, **extra: Any) -> Fund:
    """A fund-list row as the API returns it (live values as defaults)."""
    data: dict[str, Any] = {
        "securityID": fund_id,
        "securityName": name,
        "fundType": fund_type,
        "price": 10.0,
        "currencyShortName": "EGP",
        "cutOffTime": "11:00 AM",
        "subscriptionsDays": SUN_THU,
        "redemptionsDays": SUN_THU,
    }
    data.update(extra)
    return Fund.model_validate(data)


# Shaped like the live fund list (GET /api/Funds/1).
MM = row(10102721, "EFG Hermes Money Market Fund", "Money Market")
EQ = row(10102719, "EFG Hermes Equity Fund", "Equity")
EQ_SHARIA = row(10102720, "EFG Hermes Equity Shariah Fund", "Equity")
GLD = row(
    10102688,
    "EFG Hermes Gold Fund",
    "Commodities",
    isGoldFund=True,
    subscriptionsDays=["M", "T", "W", "Th", "S"],
    redemptionsDays=["M", "T", "W", "Th", "S"],
)
FI_USD = row(
    10102722,
    "EFG Hermes USD Fixed Income Fund",
    "Fixed income",
    currencyShortName="USD",
    redemptionsDays=["W"],
)


@pytest.fixture(autouse=True)
def _fresh_log_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fund_rules, "_logged", set())


class TestRulesFromTheRow:
    @pytest.mark.parametrize(
        ("fund", "valuation", "currency"),
        [
            (MM, Valuation.BACKWARD, "EGP"),
            (EQ, Valuation.FORWARD, "EGP"),
            (EQ_SHARIA, Valuation.FORWARD, "EGP"),
            (GLD, Valuation.FORWARD, "EGP"),
            (FI_USD, Valuation.FORWARD, "USD"),
        ],
        ids=["MM", "EQ", "EQ-Sharia", "GLD", "FI-USD"],
    )
    def test_each_fund(self, fund: Fund, valuation: Valuation, currency: str) -> None:
        terms = rules_for(fund)
        assert terms.valuation is valuation
        assert terms.currency == currency
        assert terms.cut_off == time(11, 0)

    def test_day_codes(self) -> None:
        # weekday(): Monday 0 ... Sunday 6; "S" is Sunday.
        assert rules_for(EQ).subscription_days == {6, 0, 1, 2, 3}
        assert rules_for(GLD).subscription_days == {6, 0, 1, 2, 3}
        assert rules_for(FI_USD).subscription_days == {6, 0, 1, 2, 3}
        assert rules_for(FI_USD).redemption_days == {2}

    def test_missing_fields_use_defaults_and_log_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bare = Fund.model_validate({"securityID": 99, "price": 5.0})
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(fund_rules, "_log", structlog.get_logger("younit.fund_rules"))
            first = rules_for(bare)
            rules_for(bare)
        assert first.valuation is Valuation.FORWARD
        assert first.subscription_days == first.redemption_days == {6, 0, 1, 2, 3}
        assert first.cut_off == time(12, 0)
        assert first.currency == "EGP"
        fields = sorted(e["field"] for e in logs if e["event"] == "fund_rule_default")
        assert fields == [
            "currencyShortName",
            "cutOffTime",
            "fundType",
            "redemptionsDays",
            "subscriptionsDays",
        ]

    def test_unreadable_values_use_defaults(self) -> None:
        odd = row(98, "Odd Fund", "Equity", cutOffTime="noon", subscriptionsDays=["X", "?"])
        terms = rules_for(odd)
        assert terms.cut_off == time(12, 0)
        assert terms.subscription_days == {6, 0, 1, 2, 3}


class TestEffectiveOrderDay:
    @pytest.mark.parametrize("fund", [MM, EQ, EQ_SHARIA, GLD, FI_USD], ids=lambda f: f.name)
    def test_before_and_after_the_cut_off(self, fund: Fund) -> None:
        assert effective_order_day(fund, at(WED, 10, 59)) == WED
        assert effective_order_day(fund, at(WED, 11)) == THU
        assert effective_order_day(fund, at(WED, 16)) == THU

    @pytest.mark.parametrize("fund", [MM, EQ, EQ_SHARIA, FI_USD], ids=lambda f: f.name)
    def test_thursday_after_the_cut_off_is_sunday(self, fund: Fund) -> None:
        assert effective_order_day(fund, at(THU, 13)) == SUN

    @pytest.mark.parametrize("day", [FRI, SAT])
    def test_weekend_order_counts_for_sunday(self, day: date) -> None:
        assert effective_order_day(EQ, at(day, 9)) == SUN

    def test_gold_follows_its_api_days(self) -> None:
        # The live gold row lists "S" (Sunday) too, so Thursday evening counts for Sunday.
        assert effective_order_day(GLD, at(THU, 13)) == SUN

    def test_monday_to_thursday_fund_moves_to_monday(self) -> None:
        mon_thu = row(97, "Mon-Thu Fund", "Commodities", subscriptionsDays=["M", "T", "W", "Th"])
        assert effective_order_day(mon_thu, at(THU, 13)) == MON
        assert effective_order_day(mon_thu, at(SUN, 9)) == MON

    def test_usd_fund_redemptions_are_weekly(self) -> None:
        assert effective_order_day(FI_USD, at(WED, 10), "redemption") == WED
        assert effective_order_day(FI_USD, at(WED, 12), "redemption") == date(2026, 11, 25)
        assert effective_order_day(FI_USD, at(SUN, 9), "redemption") == date(2026, 11, 25)
        # Subscriptions stay daily.
        assert effective_order_day(FI_USD, at(SUN, 9)) == SUN

    def test_cut_off_uses_cairo_time(self) -> None:
        utc = ZoneInfo("UTC")
        # 08:30 UTC is 10:30 Cairo (before 11:00); 09:30 UTC is 11:30 Cairo.
        assert effective_order_day(EQ, datetime(2026, 11, 18, 8, 30, tzinfo=utc)) == WED
        assert effective_order_day(EQ, datetime(2026, 11, 18, 9, 30, tzinfo=utc)) == THU

    def test_next_business_day(self) -> None:
        assert next_business_day(EQ, WED) == THU
        assert next_business_day(EQ, THU) == SUN
        assert next_business_day(FI_USD, WED, "redemption") == date(2026, 11, 25)
