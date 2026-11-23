# Market data

Younit covers the Egyptian Exchange (EGX) and NILEX. Prices are in EGP and times are Cairo time. Market data works on any computer: no enrollment is needed.

## Market hours

The market is open **Sunday to Thursday, 10:00 to 14:30 Cairo time**, except public holidays. Check it from code with:

```python
client.market_status()
```

## Quotes: a snapshot

```python
quote = client.quote("COMI")
print(quote.last, quote.min_price, quote.max_price)
```

A quote is a one-off snapshot. **During market hours it can show the previous close instead of the live price.** For live prices, use streaming.

Quotes count toward the reads limit (200 per minute). Asking for a quote in a loop wastes the limit; see [rate limits](rate-limits.md).

## Streaming: live prices

Streaming pushes every change to you as it happens, and it does not count toward the API rate limits.

```python
def on_update(update):
    print(update)


sub = client.streaming.subscribe_quote("COMI", on_update=on_update)
# ... your program runs ...
client.streaming.unsubscribe(sub)
```

One connection carries many symbols: subscribe to each symbol you need, from the same `Client`. Example: `examples/16_streaming_quote.py`.

## Price history (candles)

```python
from datetime import date
from younit import ChartPeriod

candles = client.historical_prices(
    "COMI",
    period=ChartPeriod.DAY,
    date_from=str(date(2026, 1, 1)),
    date_to=str(date(2026, 11, 1)),
)
```

What to know about the candles:

- **`period` is the candle size** (one candle per day, week, month or year), not how far back to look. The dates you pass set the range.
- **Today's daily candle appears the next trading day.** For today, use the trade tape (below) or streaming.
- **The daily `open` is usually the previous day's close**, not the first trade of the day.
- **The daily `close` is the last trade of the day.** It is not always exactly the official EGX closing price.
- **Prices are adjusted for splits and bonus shares, not for dividends.**
- Price history is a heavy read: 20 per minute. Download once and keep the data, rather than asking again.

Example: `examples/03_historical_prices.py`.

## Intraday data: the trade tape

There is no intraday candle history yet (it is planned). You can build your own intraday candles from the **trade tape**: one event for every executed trade.

```python
sub = client.streaming.subscribe_trades("HRHO", on_update=on_trade)
```

- When you subscribe, the server first **replays all of today's trades from the open**, then streams new trades live.
- The replay can arrive **out of order**: sort by time, then by ticket number.
- Each trade has price, volume, side, ticket and time. The time is `HHMMSS` in **UTC** with no date (`080000` is 10:00 Cairo in winter).
- Ticket numbers are exchange-wide, so gaps between them are normal.

`examples/19_streaming_trades.py` does all of this and builds 1-minute candles (5 or 15 minutes with one setting).

## Stocks and markets

- `client.search_stocks("COM")` finds stocks by partial ticker.
- Symbols cover **EGX and NILEX**. The SDK finds the right market for each symbol; results include the market name.
- Lists such as top gainers and losers and trending stocks are available too; see the examples.

The full stock list is loaded once when a `Client` starts. That is one more reason to keep one `Client` open instead of creating new ones.

## Questions

[support@younit.io](mailto:support@younit.io)
