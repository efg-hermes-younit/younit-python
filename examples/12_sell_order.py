"""Example 12 — Close (sell) an existing position.

⚠️  WARNING: This places a REAL sell order using real shares.

This example demonstrates:
- Fetching your current position for a symbol
- Selling your full sellable quantity to close it out
- Handling the case where you hold nothing to sell

Prerequisites:
- Set TRADING_ID and API_KEY in your environment or .env
- You must already hold a position in SYMBOL (see example 08/09 to open one)
"""

from younit import Client
from younit.exceptions import APIError, InsufficientFunds, InvalidOrder, OrderRejected

SYMBOL = "ABUK"

with Client() as client:
    pos = client.position(SYMBOL)

    if pos is None or pos.quantity <= 0:
        raise SystemExit(f"No position found for {SYMBOL}. Nothing to close.")

    print(f"Current {SYMBOL} position:")
    print(f"  Quantity held:       {pos.quantity}")
    print(f"  Available to sell:   {pos.qty_valid_for_sale}")
    print(f"  Average buy price:   {pos.average_price:.4f} EGP")
    print(f"  Current market price:{pos.market_price:.4f} EGP")
    print(f"  Unrealized P&L:      {pos.unrealized_pnl:+.2f} EGP ({pos.unrealized_pnl_pct:+.2f}%)")

    price = client.live_price(SYMBOL)
    print(f"Live price: {price.last:.2f} EGP (source: {price.source})")
    # limit_price = round(price.last*0.95, 1)  # 1% below market
    # limit_price = round(price.min_price*1.01, 1)  # 1% below market
    limit_price = round(price.max_price * 0.98, 1)  # 1% below market

    try:
        # order = client.sell_market(
        #     symbol=SYMBOL,
        #     qty=1,               # expire_date is now auto-supplied
        #     settlement="t2",     # same-day settlement close
        # )

        order = client.sell_limit(
            symbol=SYMBOL,
            qty=1,
            price=limit_price,
            settlement="t2",
        )

        print(f"OK: Order submitted — orderId: {order.order_id}")
        print(f"    status: {order.status}")
        # status_text is the real, populated status (status is reserved for
        # unconfirmed numeric codes and is currently always None)
        print(f"    status_text: {order.status_text}")

    except InsufficientFunds as exc:
        print(f"FAILED: Insufficient funds: {exc}")
    except InvalidOrder as exc:
        print(f"FAILED: Invalid order parameters: {exc}")
    except OrderRejected as exc:
        print(f"FAILED: Order rejected by exchange: {exc}")
    except APIError as exc:
        print(f"FAILED: Order request failed ({exc.status_code}): {exc.message}")
