"""Example 01 — Prices for an EGX stock: snapshot, live price and today's open.

This example demonstrates:
- How to create a Client from environment variables
- quote(): the price snapshot with today's order price range and trading flags.
  During market hours its last price can be the previous close.
- live_price(): the current price from the live feed (last, bid, ask,
  previous close and today's order price range)
- today_open() and today_candles(): today's real opening price (the first
  trade) and intraday candles, built from the exchange trade tape

The quote() call returns a Quote object (see models/market_data.py for
the full field list and types) — the fields used below are a subset.

Prerequisites:
- Set TRADING_ID and API_KEY in your environment or .env
"""

from younit import Client

SYMBOL = "HRHO"  # EFG Hermes Holding

# All credentials are loaded from environment variables.
# Never hardcode credentials in scripts.

with Client() as client:
    # Snapshot: order price range and trading flags
    quote = client.quote(SYMBOL)

    print(f"Ticker:       {quote.symbol}")
    print(f"Snapshot:     {quote.last:.2f} EGP (can be the previous close during market hours)")
    print(f"Price range:  {quote.min_price:.2f} - {quote.max_price:.2f} EGP")
    print(f"Intraday:     {quote.is_intraday}")
    print(f"T+1:          {quote.is_tplus1}")

    # Market status: the open/closed mapping is empirically derived from live
    # observation, pending official confirmation from the backend team.
    print(f"\nMarket status: {client.market_status()}")

    # Live price from the streaming feed (falls back to the snapshot if the
    # feed does not answer in time; see price.source)
    price = client.live_price(SYMBOL)
    print(f"\nLive price:     {price.last:.2f} EGP (source: {price.source})")
    print(f"Bid / ask:      {price.bid} / {price.ask}")
    print(f"Previous close: {price.previous_close}")

    # Today's real open and intraday candles from the trade tape
    candles = client.today_candles(SYMBOL, minutes=60)
    if not candles:
        print("\nNo trades yet today (before the open, or a holiday).")
    else:
        print(f"\nToday's open:   {candles[0].open:.2f} EGP (first trade)")
        print("Hourly candles (Cairo time):")
        for c in candles:
            start = f"{c.timestamp:%H:%M}" if c.timestamp else ""
            print(
                f"  {start:<6} open {c.open:>8.2f}  high {c.high:>8.2f}  "
                f"low {c.low:>8.2f}  close {c.close:>8.2f}  volume {c.volume:>12,.0f}"
            )
