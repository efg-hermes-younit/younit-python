"""Example 19: Stream the trade tape for a stock and build 1-minute candles.

This example demonstrates:
- Subscribing to the trade tape (SecurityTrades stream) with subscribe_trades()
- Receiving one event per executed trade (price, volume, time, ticket, side)
- De-duplicating trades and sorting them by time
- Building OHLCV candles from the trades and printing them as a table

How the trade tape arrives:
- On subscribe, the server first sends the trades of the day so far, NOT in
  time order, then live trades as they happen. Sort by time before using them.
- last_updated is an "HHMMSS" time string in UTC with no date. This example
  adds today's date and converts it to Cairo time.
- The same trade can arrive more than once, so trades are de-duplicated by
  their key (or ticket number when there is no key).

Read-only: no orders are placed.

Prerequisites:
- Run `uv sync` in the repo folder
- Set TRADING_ID and API_KEY in your environment or .env
"""

import threading
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from younit import Client, TradeUpdate

SYMBOL = "HRHO"

# How many seconds to stream before exiting
STREAM_SECONDS = 60

# Candle size in minutes
CANDLE_MINUTES = 1

CAIRO = ZoneInfo("Africa/Cairo")


def trade_time(hhmmss: str | None) -> datetime | None:
    """Convert an "HHMMSS" UTC time string (no date) to a Cairo datetime for today."""
    if not hhmmss or not hhmmss.strip().isdigit():
        return None
    text = hhmmss.strip().zfill(6)
    try:
        utc_time = datetime.strptime(text, "%H%M%S").time()
    except ValueError:
        return None
    today_utc = datetime.now(UTC).date()
    return datetime.combine(today_utc, utc_time, tzinfo=UTC).astimezone(CAIRO)


def ticket_sort_key(ticket: str | None) -> tuple[int, str]:
    """Numeric tickets sort as numbers; anything else sorts after them as text."""
    if ticket and ticket.isdigit():
        return (0, ticket.zfill(20))
    return (1, ticket or "")


with Client() as client:
    # Callbacks run on Lightstreamer's background thread, so guard the dict.
    lock = threading.Lock()
    trades: dict[str, TradeUpdate] = {}

    def on_update(update: TradeUpdate) -> None:
        trade_id = update.key or update.ticket_number
        if trade_id is None:
            return
        with lock:
            trades[trade_id] = update  # a repeated trade replaces the earlier copy

    def on_error(exc: Exception) -> None:
        print(f"[ERROR] Streaming error: {exc}")

    print(f"Subscribing to the {SYMBOL} trade tape...")
    sub = client.streaming.subscribe_trades(SYMBOL, on_update, on_error)

    print(f"Subscribed. Streaming for {STREAM_SECONDS}s. Press Ctrl+C to stop early.\n")
    try:
        time.sleep(STREAM_SECONDS)
    except KeyboardInterrupt:
        pass

    print("Unsubscribing...")
    client.streaming.unsubscribe(sub)

    with lock:
        received = list(trades.values())

    # Keep trades with a time and a price; drop rows the server deleted.
    timed = [
        (when, t)
        for t in received
        if t.command != "DELETE"
        and t.price is not None
        and (when := trade_time(t.last_updated)) is not None
    ]
    timed.sort(key=lambda item: (item[0], ticket_sort_key(item[1].ticket_number)))

    if not timed:
        print(
            f"\nNo trades received for {SYMBOL}: market may be closed, "
            "or check the streaming connection."
        )
    else:
        # Build OHLCV candles from the sorted trades.
        candles: dict[datetime, dict[str, float]] = {}
        for when, t in timed:
            minute = when.replace(second=0, microsecond=0)
            start = minute - timedelta(minutes=minute.minute % CANDLE_MINUTES)
            price = float(t.price or 0.0)
            volume = float(t.volume or 0)
            candle = candles.get(start)
            if candle is None:
                candles[start] = {
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": volume,
                    "trades": 1,
                }
            else:
                candle["high"] = max(candle["high"], price)
                candle["low"] = min(candle["low"], price)
                candle["close"] = price
                candle["volume"] += volume
                candle["trades"] += 1

        print(f"\n{CANDLE_MINUTES}-minute candles for {SYMBOL} (Cairo time):\n")
        print(
            f"  {'Time':<6} {'Open':>9} {'High':>9} {'Low':>9} {'Close':>9} "
            f"{'Volume':>12} {'Trades':>7}"
        )
        for start, c in candles.items():
            print(
                f"  {start:%H:%M} {c['open']:>9.2f} {c['high']:>9.2f} {c['low']:>9.2f} "
                f"{c['close']:>9.2f} {c['volume']:>12,.0f} {int(c['trades']):>7}"
            )

        total_volume = sum(float(t.volume or 0) for _, t in timed)
        print(f"\nTotal trades: {len(timed)}")
        print(f"First trade:  {timed[0][0]:%Y-%m-%d %H:%M:%S %Z}")
        print(f"Last trade:   {timed[-1][0]:%Y-%m-%d %H:%M:%S %Z}")
        print(f"Total volume: {total_volume:,.0f}")

    print("Done.")
