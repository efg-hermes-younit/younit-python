"""Fund order rules for paper trading. Every fund rule lives in this module.

- Execution day: the first call on a later Cairo trading day (Sunday to
  Thursday) after the order was placed.
- Price source: the fund-list price (``Fund.nav``) at that moment, which is
  the previous day's price.
- Subscription: cash is reserved at placement (quantity x order price + fees).
  At execution the order buys the largest whole number of units, up to the
  units asked for, that the reserved cash covers after fees. The rest is
  released. Zero units means the order is rejected and everything released.
- Redemption: the units are reserved at placement; at execution the account
  receives units x price minus fees.
- Fees: :meth:`FundRules.fee`, 0 by default, configured separately from stock fees.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from younit.paper.session import CAIRO_TZ, is_trading_day

_EPSILON = 1e-9
REJECTED_PRICE_REASON = "Fund price rose above the reserved cash."


@dataclass(frozen=True)
class FundRules:
    """Configurable fund rules. Defaults: no fees."""

    fee_bps: float = 0.0
    flat_fee: float = 0.0

    def fee(self, value: float) -> float:
        """Fee in EGP for a fund subscription or redemption of ``value`` EGP."""
        if value <= 0:
            return 0.0
        return round(self.flat_fee + value * self.fee_bps / 10_000, 2)

    def subscription_reserve(self, units: int, order_price: float) -> float:
        """Cash reserved at placement: the order amount plus its fees."""
        amount = units * order_price
        return round(amount + self.fee(amount), 2)

    def execution_due(self, placed_at: datetime, now: datetime) -> bool:
        """True on the first call on a later Cairo trading day."""
        placed_day = placed_at.astimezone(CAIRO_TZ).date()
        today = now.astimezone(CAIRO_TZ).date()
        return today > placed_day and is_trading_day(today)

    def units_to_buy(self, requested: int, price: float, reserved: float) -> int:
        """Largest whole n <= requested with n x price + fees(n x price) <= reserved."""
        if price <= 0:
            return 0
        units = min(requested, math.floor(reserved / price + _EPSILON))
        while units > 0 and units * price + self.fee(units * price) > reserved + _EPSILON:
            units -= 1
        return max(units, 0)

    def subscription_cost(self, units: int, price: float) -> tuple[float, float]:
        """(total charged, fees) for buying ``units`` at ``price``."""
        amount = units * price
        fees = self.fee(amount)
        return round(amount + fees, 2), fees

    def redemption_proceeds(self, units: int, price: float) -> tuple[float, float]:
        """(cash paid out, fees) for redeeming ``units`` at ``price``."""
        amount = units * price
        fees = self.fee(amount)
        return round(amount - fees, 2), fees
