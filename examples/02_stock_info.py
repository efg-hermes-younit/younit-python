"""Example 02 — Get full stock details (price, limits, T+1, intraday).

This example demonstrates:
- Listing the markets the SDK resolves tickers in (EGX and NILEX)
- Listing the stocks of each market
- Fetching complete trading information for a stock
- Using a NILEX ticker directly, without passing its market
- Understanding price limits for order validation
- Filtering the full stock universe by instrument class or same-day
  trading eligibility

Tickers are looked up in every configured market (by default EGX = 1 and
NILEX = 18), so quote("HBCO") just works. list_stocks() and the class
filters still default to EGX (market_id=1); pass market_id=18 for NILEX.

Read-only: no orders are placed.

Prerequisites:
- Set TRADING_ID and API_KEY in your environment or .env
"""

from younit import Client

with Client() as client:
    # markets() needs no API call: {market_id: short name}
    print(f"=== Markets: {client.markets()} ===")
    print()

    for market_id, market_name in client.markets().items():
        stocks = client.list_stocks(market_id=market_id)
        print(f"=== Stocks on {market_name} (market {market_id}, {len(stocks)} total, first 5) ===")
        for s in stocks[:5]:
            print(
                f"  [{s.stock_id}] {s.symbol or '':<8} {s.short_name or '':<22}"
                f"  reuters={s.reuters_code or '':<10}  ccy={s.currency}  auction={s.is_auction}"
                f"  market={s.market_name}"
            )
        print()

    # stock_info() is an alias for quote() — returns the same data
    info = client.stock_info("HRHO")  # EFG Hermes Holding

    print("=== Stock Trading Info ===")
    print(f"Symbol:           {info.symbol}")
    print(f"Name:             {info.name}")
    print(f"Market:           {info.market_name} (market {info.market_id})")
    print(f"Last price:       {info.last:.2f} EGP")
    print(f"Min order price:  {info.min_price:.2f} EGP  (price floor for limit orders)")
    print(f"Max order price:  {info.max_price:.2f} EGP  (price ceiling for limit orders)")
    print(f"Intraday (T+0):   {info.is_intraday}")
    print(f"T+1 settlement:   {info.is_tplus1}")

    # This info is used internally by buy()/sell() to validate limit order
    # prices before submitting them to the exchange.
    print()

    # A NILEX ticker resolves to market 18 on its own — no market_id needed.
    hbco = client.quote("HBCO")  # Hepco for Commercial Investments
    print("=== NILEX Quote ===")
    print(f"{hbco.symbol} on {hbco.market_name} (market {hbco.market_id}): {hbco.last:.2f} EGP")
    print()

    # list_by_class()/list_same_day_eligible()/list_otc() are thin,
    # in-memory filters over list_stocks() — no extra API calls.
    tbills = client.list_by_class("LocalSecurity_IN")
    print(f"=== LocalSecurity_IN ({len(tbills)} total) ===")

    same_day = client.list_same_day_eligible()
    print(f"=== Same-day (T+0) eligible stocks ({len(same_day)} total) ===")

    otc = client.list_otc()
    print(f"=== OTC stocks ({len(otc)} total) ===")
