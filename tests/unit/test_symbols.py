"""Unit tests for the symbol cache."""

from __future__ import annotations

import pytest

from younit.exceptions import AmbiguousSymbol, InvalidSymbol
from younit.symbols import SymbolCache

SAMPLE_STOCKS = [
    {"stockId": 1001, "symbol": "COMI", "stockName": "Commercial International Bank"},
    {"stockId": 1002, "symbol": "HRHO", "stockName": "EFG Hermes Holding"},
    {"stockId": 1003, "symbol": "ETEL", "stockName": "Telecom Egypt"},
    {"stockId": 1004, "symbol": "MNHD", "stockName": "Medinet Nasr for Housing"},
]

# Shape of GET /api/stocks/market/18 rows (no "symbol"; reuterCode only).
NILEX_STOCKS = [
    {"id": 1098820, "reuterCode": "HBCO.CA", "marketId": 18},
    {"id": 104787, "reuterCode": "INEG.CA ", "marketId": 18},
]


# Real GET /api/stocks/market/1 rows from production (2026-11-29): no "symbol",
# no "stockId", no "stockName"; the company name is in "name".
PRODUCTION_STOCKS = [
    {
        "reuterCode": "COMI.CA",
        "isAuctionStock": False,
        "shortName": "Commercial Bank",
        "name": "Commercial International Bank (C.I.B.)",
        "currencyShortName": "EGP",
        "dailyLimit": None,
        "securityClassId": None,
        "subMarketId": None,
        "subMarketName": None,
        "marginPercentage": None,
        "id": 536,
        "orderLimit": 0,
        "currencyCode": 1,
        "currencyRate": 1,
        "marketId": 1,
    },
    {
        "reuterCode": "HRHO.CA",
        "isAuctionStock": False,
        "shortName": "EFG HOLDING",
        "name": "EFG HOLDING",
        "currencyShortName": "EGP",
        "dailyLimit": None,
        "securityClassId": None,
        "subMarketId": None,
        "subMarketName": None,
        "marginPercentage": None,
        "id": 649,
        "orderLimit": 0,
        "currencyCode": 1,
        "currencyRate": 1,
        "marketId": 1,
    },
]


def _two_market_cache() -> SymbolCache:
    cache = SymbolCache((1, 18))
    cache.load(SAMPLE_STOCKS, market_id=1)
    cache.load(NILEX_STOCKS, market_id=18)
    return cache


class TestSymbolCache:
    def test_not_loaded_initially(self) -> None:
        cache = SymbolCache()
        assert not cache.is_loaded

    def test_load_populates_cache(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        assert cache.is_loaded

    def test_resolve_success(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        assert cache.resolve("COMI") == (1, 1001)
        assert cache.resolve("HRHO") == (1, 1002)

    def test_name_for_returns_the_stock_list_name(self) -> None:
        cache = _two_market_cache()
        assert cache.name_for("hrho") == "EFG Hermes Holding"
        assert cache.name_for("HRHO", 1) == "EFG Hermes Holding"
        assert cache.name_for("HRHO", 18) is None
        assert cache.name_for("HBCO") is None  # NILEX rows carry no stockName
        assert cache.name_for("FAKE") is None

    def test_name_for_is_none_before_the_cache_is_loaded(self) -> None:
        assert SymbolCache().name_for("COMI") is None

    def test_name_for_reads_the_name_field_of_production_rows(self) -> None:
        cache = SymbolCache()
        cache.load(PRODUCTION_STOCKS, market_id=1)
        assert cache.resolve("HRHO") == (1, 649)
        assert cache.name_for("HRHO", 1) == "EFG HOLDING"
        assert cache.name_for("COMI") == "Commercial International Bank (C.I.B.)"

    def test_name_for_falls_back_to_short_name(self) -> None:
        cache = SymbolCache()
        cache.load([{"id": 1, "reuterCode": "ABCD.CA", "shortName": "Abcd Co", "name": ""}])
        assert cache.name_for("ABCD") == "Abcd Co"

    def test_resolve_case_insensitive(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        assert cache.resolve("comi") == (1, 1001)
        assert cache.resolve("Comi") == (1, 1001)

    def test_resolve_unknown_raises(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        with pytest.raises(InvalidSymbol) as exc_info:
            cache.resolve("FAKE")
        assert exc_info.value.symbol == "FAKE"
        assert exc_info.value.market_id == 1

    def test_resolve_not_loaded_raises(self) -> None:
        cache = SymbolCache()
        with pytest.raises(RuntimeError, match="not loaded"):
            cache.resolve("COMI")

    def test_lookup_by_stock_id(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        assert cache.lookup(1001) == "COMI"
        assert cache.lookup(9999) is None

    def test_search(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        results = cache.search("COM")
        symbols = [sym for _, sym, _ in results]
        assert "COMI" in symbols

    def test_search_no_results(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        results = cache.search("ZZZZ")
        assert results == []

    def test_all_symbols(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        symbols = cache.all_symbols()
        assert "COMI" in symbols
        assert "HRHO" in symbols
        assert len(symbols) == 4

    def test_reload_replaces_cache(self) -> None:
        cache = SymbolCache()
        cache.load(SAMPLE_STOCKS)
        assert cache.resolve("COMI") == (1, 1001)

        # Reload with different data
        cache.load([{"stockId": 2001, "symbol": "NEWSTOCK", "stockName": "New Corp"}])
        with pytest.raises(InvalidSymbol):
            cache.resolve("COMI")
        assert cache.resolve("NEWSTOCK") == (1, 2001)


class TestMultiMarketSymbolCache:
    def test_resolves_each_symbol_to_its_own_market(self) -> None:
        cache = _two_market_cache()
        assert cache.resolve("COMI") == (1, 1001)
        assert cache.resolve("HBCO") == (18, 1098820)
        assert cache.resolve("ineg") == (18, 104787)

    def test_reuter_code_whitespace_is_trimmed(self) -> None:
        cache = SymbolCache()
        cache.load([{"id": 7, "reuterCode": " ABCD.CA  "}, {"id": 8, "reuterCode": "   "}])
        assert cache.resolve("ABCD") == (1, 7)
        assert cache.all_symbols() == ["ABCD"]

    def test_market_id_limits_the_search(self) -> None:
        cache = _two_market_cache()
        assert cache.resolve("HBCO", market_id=18) == (18, 1098820)
        with pytest.raises(InvalidSymbol) as exc_info:
            cache.resolve("HBCO", market_id=1)
        assert exc_info.value.market_ids == (1,)

    def test_symbol_in_both_markets_is_ambiguous(self) -> None:
        cache = _two_market_cache()
        cache.load([*NILEX_STOCKS, {"id": 5555, "reuterCode": "COMI.CA"}], market_id=18)
        with pytest.raises(AmbiguousSymbol, match="market_id") as exc_info:
            cache.resolve("COMI")
        assert exc_info.value.market_ids == (1, 18)
        assert isinstance(exc_info.value, InvalidSymbol)
        assert cache.resolve("COMI", market_id=18) == (18, 5555)

    def test_unknown_symbol_lists_markets_searched(self) -> None:
        cache = _two_market_cache()
        with pytest.raises(InvalidSymbol, match=r"markets 1 \(EGX\), 18 \(NILEX\)") as exc_info:
            cache.resolve("FAKE")
        assert exc_info.value.market_ids == (1, 18)

    def test_loading_one_market_keeps_the_others(self) -> None:
        cache = _two_market_cache()
        cache.load([{"id": 42, "reuterCode": "NEW.CA"}], market_id=18)
        assert cache.resolve("COMI") == (1, 1001)
        assert cache.resolve("NEW") == (18, 42)
        with pytest.raises(InvalidSymbol):
            cache.resolve("HBCO")

    def test_failed_market_counts_as_attempted_and_is_named_in_errors(self) -> None:
        cache = SymbolCache((1, 18))
        cache.load(SAMPLE_STOCKS, market_id=1)
        assert not cache.is_loaded
        cache.mark_failed(18, "ServerError: boom")
        assert cache.is_loaded
        with pytest.raises(InvalidSymbol, match=r"refresh_symbols\(\)") as exc_info:
            cache.resolve("HBCO")
        assert exc_info.value.failed_markets == {18: "ServerError: boom"}
        assert "Market 18 (NILEX) failed to load" in str(exc_info.value)

    def test_search_covers_all_markets(self) -> None:
        cache = _two_market_cache()
        assert cache.search("HB") == [(18, "HBCO", 1098820)]
        assert {m for m, _, _ in cache.search("")} == {1, 18}
