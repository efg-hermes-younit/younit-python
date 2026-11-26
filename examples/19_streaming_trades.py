"""Example 19: Today's candles and real opening price from the trade tape.

This example demonstrates:
- client.today_candles(): today's intraday OHLCV candles, built from the
  exchange trade tape (SecurityTrades stream)
- client.today_open(): today's real opening price (the first trade)

How it works:
- On subscribe, the server replays the day's trades so far (not in time order,
  sometimes repeated), then sends live trades. today_candles() collects them
  until the replay stops, de-duplicates and sorts them, converts the UTC trade
  times to Cairo time and groups them into candles.
- historical_prices() only has past days, and its daily open is the previous
  close. The streaming quote's open is the previous close too. For today's real
  open and intraday prices, use the trade tape.

Read-only: no orders are placed.

Prerequisites:
- Run `uv sync` in the repo folder
- Set TRADING_ID and API_KEY in your environment or .env
"""

from younit import Client

SYMBOL = "ATLC"

# Candle size in minutes
CANDLE_MINUTES = 15

with Client() as client:
    candles = client.today_candles(SYMBOL, minutes=CANDLE_MINUTES)
    if not candles:
        print(f"No trades yet today for {SYMBOL} (before the open, or a holiday).")
    else:
        print(f"{CANDLE_MINUTES}-minute candles for {SYMBOL} (Cairo time):\n")
        print(f"  {'Time':<6} {'Open':>9} {'High':>9} {'Low':>9} {'Close':>9} {'Volume':>12}")
        for c in candles:
            start = f"{c.timestamp:%H:%M}" if c.timestamp else ""
            print(
                f"  {start:<6} {c.open:>9.2f} {c.high:>9.2f} {c.low:>9.2f} "
                f"{c.close:>9.2f} {c.volume:>12,.0f}"
            )
        print(f"\nTotal volume: {sum(c.volume for c in candles):,.0f}")

    print(f"Today's open (first trade): {client.today_open(SYMBOL)}")
