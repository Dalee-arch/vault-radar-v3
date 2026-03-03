"""
Tests for the fast screener.
Run: python3 -m pytest tests/test_screener.py -v
"""

import sys
sys.path.insert(0, ".")

from data.universe import build_universe
from engine.screener import FastScreener


def _make_ticker(symbol: str, volume: float, change_pct: float) -> dict:
    return {
        "symbol": symbol,
        "lastPrice": "10.0",
        "quoteVolume": str(volume),
        "priceChangePercent": str(change_pct),
    }


def test_watchlist_always_passes():
    tickers = [
        _make_ticker("BTCUSDT", 500_000_000, 0.1),
        _make_ticker("RENDERUSDT", 1_000_000, 0.1),
    ]
    universe = build_universe(tickers, watchlist=["RENDERUSDT"])
    ticker_map = {t["symbol"]: t for t in tickers}

    screener = FastScreener(config={"max_screened_pairs": 20})
    results = screener.screen(universe, ticker_map, watchlist=["RENDERUSDT"])

    passed = {r.symbol for r in results if r.passed}
    assert "RENDERUSDT" in passed, "Watchlist symbol should always pass"


def test_volume_anomaly_detection():
    """2x volume spike should trigger volume anomaly flag."""
    # Simulate avg daily = 5M, current = 12M (2.4x)
    tickers = [_make_ticker("SOLUSDT", 60_000_000, 0.5)]
    universe = build_universe(tickers, watchlist=[])
    ticker_map = {t["symbol"]: t for t in tickers}

    # Pre-load volume cache: avg_daily = 25M → 60M = 2.4x anomaly
    vol_cache = {"SOLUSDT": {"avg_hourly": 1_000_000, "avg_daily": 25_000_000}}
    screener = FastScreener(config={"volume_anomaly_multiplier": 2.0, "max_screened_pairs": 20}, volume_cache=vol_cache)
    results = screener.screen(universe, ticker_map)

    passed = {r.symbol for r in results if r.passed}
    assert "SOLUSDT" in passed, "Volume anomaly should trigger pass"


def test_momentum_threshold():
    """3%+ price change should pass momentum filter."""
    tickers = [_make_ticker("TAOUSDT", 10_000_000, 4.5)]
    universe = build_universe(tickers, watchlist=[])
    ticker_map = {t["symbol"]: t for t in tickers}

    screener = FastScreener(config={"momentum_threshold_pct": 3.0, "max_screened_pairs": 20})
    results = screener.screen(universe, ticker_map)

    passed = {r.symbol for r in results if r.passed}
    assert "TAOUSDT" in passed, "4.5% move should pass momentum threshold"


def test_btc_divergence():
    """Token up while BTC down should be flagged."""
    tickers = [
        _make_ticker("BTCUSDT", 500_000_000, -3.0),
        _make_ticker("RENDERUSDT", 8_000_000, 4.0),
    ]
    universe = build_universe(tickers, watchlist=[])
    ticker_map = {t["symbol"]: t for t in tickers}
    btc_ticker = ticker_map["BTCUSDT"]

    screener = FastScreener(config={"btc_divergence_pct": 2.0, "max_screened_pairs": 20})
    results = screener.screen(universe, ticker_map, btc_ticker=btc_ticker)

    passed = {r.symbol for r in results if r.passed}
    assert "RENDERUSDT" in passed, "BTC divergence should trigger pass"


def test_max_cap():
    """Should never forward more than max_screened_pairs."""
    tickers = [_make_ticker(f"TOK{i}USDT", 10_000_000, 5.0) for i in range(50)]
    universe = build_universe(tickers, watchlist=[])
    ticker_map = {t["symbol"]: t for t in tickers}

    screener = FastScreener(config={"momentum_threshold_pct": 3.0, "max_screened_pairs": 10})
    results = screener.screen(universe, ticker_map)

    passed = [r for r in results if r.passed]
    assert len(passed) <= 10, f"Should cap at 10, got {len(passed)}"


def test_tier_d_excluded():
    """Pairs with <$1M volume should not appear in universe."""
    tickers = [_make_ticker("TINYCOINUSDT", 500_000, 10.0)]
    universe = build_universe(tickers, watchlist=[], min_volume_usd=1_000_000)
    assert len(universe.pairs) == 0, "Tier D pair should be excluded"


if __name__ == "__main__":
    test_watchlist_always_passes()
    test_volume_anomaly_detection()
    test_momentum_threshold()
    test_btc_divergence()
    test_max_cap()
    test_tier_d_excluded()
    print("All screener tests passed!")
