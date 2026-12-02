# Younit API rate limits

Younit has limits on how often the API can be called. They protect the platform and keep it fast for everyone. This page lists the limits, what happens when you hit one, and how to stay well under them.

## The short version

- **New orders** (placing a stock or fund order): 4 per minute, stock and fund together. Amends and cancels do not count toward these 4.
- **All order requests** (place, amend, cancel): 20 per minute in total, and at most 4 per second. New orders count toward these 20 too.
- **Reads** (quotes, balances, positions, open orders, stock lists): 200 per minute in total, and at most 10 per second.
- **Heavy reads** (full stock list, order history, fund charts, price history): 20 per minute and 5 per second, for each one separately.
- **Login:** 10 per minute and 2 per second. **Enrollment:** 3 attempts per hour.
- **Go over any limit, per minute or per second, and you are blocked for 60 seconds.** Blocked requests get HTTP 429. The block covers every request from your network address, not only the group you went over.

A normal script that keeps one `Client` open (see [good practices](good-practices.md)) stays far below all of these.

## Limits per endpoint group

The SDK calls these endpoints for you. You only need this table if you want to know which calls share a limit.

### 1. Login and enrollment

| Endpoint | Limit |
|---|---|
| `POST /api/public-keys/token` (login) | 10 per minute, 2 per second |
| `POST /api/public-keys/devices/enroll` | 3 attempts per hour |

If you go over: every request from your network address is blocked for 60 seconds.

The SDK logs in once when you create a `Client` and reuses the token for its whole life. Logging in often almost always means a `Client` is being created again and again.

### 2. Orders (signed by your computer's security chip)

| Endpoint |
|---|
| `POST /api/v1/orders/normal` (place stock order) |
| `PATCH /api/v1/orders/normal/{orderId}` (amend stock order) |
| `POST /api/v1/orders/normal/{orderId}/cancel` (cancel stock order) |
| `POST /api/v1/orders/fund` (place fund order) |
| `PATCH /api/v1/orders/fund/{orderId}` (amend fund order) |
| `POST /api/v1/orders/fund/{orderId}/cancel` (cancel fund order) |

**Limits:**

- **New orders:** 4 per minute for `POST /api/v1/orders/normal` and `POST /api/v1/orders/fund` together. Stock and fund orders share these 4.
- **All six together:** 20 per minute, and at most 4 per second. New orders count toward these 20 too.

If you go over: every request from your network address is blocked for 60 seconds, **cancels included**. You can also cancel orders from the EFG ONE app.

Amends and cancels do not count toward the 4 new orders per minute, only toward the 20 per minute for all six. A strategy that keeps amending or cancelling uses up those 20.

### 3. Reads

| Endpoint |
|---|
| `GET /api/stocks/stock-trading-info/{marketId}/{stockId}` (quote) |
| `GET /api/v1/trading/buying-power/normal/{stockId}` |
| `GET /core-services/embedded-trading/balance/{stockId}` |
| `GET /api/account-utils/GetAccountInfo` |
| `GET /api/portfolio/GetPortfolioSummary` |
| `GET /api/portfolio/GetStocksPortfolio` |
| `GET /api/portfolio/GetPortfolioSecurities` |
| `GET /api/v1/orders/{orderId}/info` |
| `POST /core-services/Orders` (open orders, read only) |
| `GET /api/stocks/stock-lists-types/{marketId}` |
| `GET /api/stocks/stocks-by-list-type/{type}/{id}/{marketId}` |
| `GET /api/stocks/stocks-analytics/{marketId}/TrendingStocks` |
| `GET /api/stocks/top-gainers-losers/{marketId}` |
| `GET /api/Funds/{marketId}` |

**Limit:** 200 per minute and at most 10 per second, for all 14 together.

If you go over: every request from your network address is blocked for 60 seconds.

For live prices, use streaming instead of asking for a quote in a loop. Streaming does not count toward these limits.

### 4. Heavy reads

| Endpoint |
|---|
| `GET /api/stocks/market/{marketId}` (full stock list, about 0.5 MB) |
| `GET /api/stocks/order-history/{marketId}/{profileId}` |
| `GET /api/Funds/order-history/{marketId}/{profileId}` |
| `GET /api/Funds/PerformanceChart/{marketId}/{fundId}/{type}` |
| `GET /api/charts/GetChartingHistoricalDataFeed` (price history) |

**Limit:** 20 per minute and 5 per second, for each endpoint separately.

If you go over: every request from your network address is blocked for 60 seconds.

The SDK downloads the full stock list once when a `Client` starts and keeps it. Price history and order history change slowly: fetch them once and keep the result instead of asking again in every loop.

## When you get blocked (HTTP 429)

1. **Stop sending.** Every request during the block is refused and does not shorten it.
2. **Wait 60 seconds.** The block always lasts 60 seconds.
3. **Then fix the cause.** A block almost always means a loop that runs too often, or a `Client` created inside a loop.

Do not retry immediately in a loop. Instant retries keep the block going.

## Things that are easy to miss

- **Limits are counted per network address.** Everything sent from the same internet connection shares the limits: two scripts, a script and the AI connector, or different people on the same office or home network. If you are blocked without having sent much, this is the likely reason.
- **Refused requests count.** A request the server rejects (wrong price, unknown order) still counts toward the limit.
- **Per second matters too.** Five cancels sent in one burst break the 4 per second limit even though they are within 20 per minute. Spread them out.

## Questions

Contact [support@younit.io](mailto:support@younit.io). If you were blocked, include the time and the error message you received.
