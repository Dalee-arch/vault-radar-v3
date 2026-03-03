"""
Fast Screener — runs on all Tier A+B pairs using only bulk ticker data.
Reduces 200 pairs → 10-20 candidates for deep analysis.
No extra API calls. Takes <1 second for entire universe.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from data.universe import Universe, MarketPair

logger = logging.getLogger(__name__)


@dataclass
class ScreenResult:
    symbol: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    priority_score: float = 0.0  # higher = process first


def _compute_btc_4h_change(btc_ticker: Optional[dict]) -> float:
    """Approximate 4H BTC change from ticker data."""
    if not btc_ticker:
        return 0.0
    # We only have 24h change from ticker, use as proxy
    # Ideally: actual 4H klines are used in regime, this is just for divergence screen
    try:
        return float(btc_ticker.get("priceChangePercent", 0))
    except (ValueError, TypeError):
        return 0.0


class FastScreener:
    """
    Screens the universe using only bulk ticker data.
    Applies 4 filters to reduce candidates for deep analysis.
    Implements anti-noise rules to prevent overload.
    """

    def __init__(self, config: dict, volume_cache: Optional[dict] = None):
        """
        Args:
            config: screening section of config.yaml
            volume_cache: symbol → avg_hourly_volume (pre-computed, optional)
        """
        self.cfg = config
        self.volume_cache = volume_cache or {}
        self._last_passed: set[str] = set()   # symbols that passed last scan
        self._cooldowns: dict[str, float] = {}  # symbol → timestamp when cooldown expires

    def screen(
        self,
        universe: Universe,
        ticker_map: dict[str, dict],
        btc_ticker: Optional[dict] = None,
        watchlist: Optional[list[str]] = None,
    ) -> list[ScreenResult]:
        """
        Screen all pairs. Returns candidates sorted by priority_score desc.

        Args:
            universe: current market universe
            ticker_map: symbol → full ticker dict from get_all_tickers()
            btc_ticker: BTC/USDT ticker dict (for divergence check)
            watchlist: symbols that always pass
        """
        watchlist_set = set(watchlist or [])
        btc_24h_chg = _compute_btc_4h_change(btc_ticker)
        now = time.time()

        candidates = universe.analysis_candidates  # Tier A + B + watchlist
        results = []
        passed_count = 0

        for pair in candidates:
            ticker = ticker_map.get(pair.symbol, {})
            result = self._screen_pair(
                pair, ticker, btc_24h_chg, watchlist_set, now
            )
            results.append(result)
            if result.passed:
                passed_count += 1

        # Anti-noise: if too many pass, tighten dynamically
        if passed_count > self.cfg.get("max_screened_pairs", 20):
            results = self._tighten(results)

        # Sort passed candidates by priority score
        passed = [r for r in results if r.passed]
        passed.sort(key=lambda r: -r.priority_score)

        max_fwd = self.cfg.get("max_screened_pairs", 20)
        final = passed[:max_fwd]

        # Update cooldowns for pairs that passed but were already in last scan
        new_passed = {r.symbol for r in final}
        for sym in new_passed:
            if sym not in self._last_passed and sym not in watchlist_set:
                pass  # fresh pass — no cooldown
        self._last_passed = new_passed

        logger.info(
            f"Screener: {len(candidates)} pairs → {len(passed)} passed → "
            f"{len(final)} forwarded to analyzer"
        )
        return final

    def _screen_pair(
        self,
        pair: MarketPair,
        ticker: dict,
        btc_24h_chg: float,
        watchlist_set: set,
        now: float,
    ) -> ScreenResult:
        reasons = []
        priority = 0.0
        passed = False

        # --- Always pass: watchlist ---
        if pair.symbol in watchlist_set:
            reasons.append("Watchlist priority")
            priority += 100
            passed = True

        # Try to parse ticker fields
        try:
            vol_24h = float(ticker.get("quoteVolume", 0))
            price_chg_24h = float(ticker.get("priceChangePercent", 0))
        except (ValueError, TypeError):
            vol_24h = pair.volume_24h_usdt
            price_chg_24h = pair.price_change_pct_24h

        # --- Check cooldown (skip non-watchlist pairs in cooldown) ---
        if pair.symbol not in watchlist_set:
            if self._cooldowns.get(pair.symbol, 0) > now:
                return ScreenResult(symbol=pair.symbol, passed=False, reasons=["Cooldown active"])

        # --- Filter 1: Volume anomaly ---
        avg_hourly = self.volume_cache.get(pair.symbol, {}).get("avg_hourly", 0)
        avg_daily = avg_hourly * 24 if avg_hourly else 0
        vol_multiplier = self.cfg.get("volume_anomaly_multiplier", 2.0)

        if avg_daily > 0 and vol_24h > avg_daily * vol_multiplier:
            ratio = vol_24h / avg_daily
            reasons.append(f"Volume anomaly: {ratio:.1f}x 7-day avg")
            priority += ratio * 10
            passed = True
        elif avg_daily <= 0 and pair.tier == "A":
            # No baseline yet — if Tier A and big move, let through
            if abs(price_chg_24h) > 5:
                reasons.append("Tier A with no volume baseline, significant move")
                priority += 5
                passed = True

        # --- Filter 2: Momentum — significant price move ---
        momentum_threshold = self.cfg.get("momentum_threshold_pct", 3.0)
        # Approximate 4H move from 24H ticker (not perfect but fast)
        # Flag anything >3% 24h or >5% 24h as momentum
        if abs(price_chg_24h) >= momentum_threshold:
            reasons.append(f"Momentum: {price_chg_24h:+.1f}% 24h change")
            priority += abs(price_chg_24h) * 3
            passed = True

        # --- Filter 3: BTC divergence ---
        divergence_threshold = self.cfg.get("btc_divergence_pct", 2.0)
        # BTC down but asset up, or vice versa
        if abs(btc_24h_chg) >= 1.0:  # only relevant if BTC is actually moving
            if btc_24h_chg < -1.0 and price_chg_24h > divergence_threshold:
                reasons.append(
                    f"BTC divergence: BTC {btc_24h_chg:+.1f}%, {pair.symbol} {price_chg_24h:+.1f}%"
                )
                priority += 30  # strong signal
                passed = True
            elif btc_24h_chg > 1.0 and price_chg_24h < -divergence_threshold:
                reasons.append(
                    f"BTC divergence (weakness): BTC {btc_24h_chg:+.1f}%, "
                    f"{pair.symbol} {price_chg_24h:+.1f}%"
                )
                priority += 20
                passed = True

        # Boost Tier A pairs (always worth analyzing)
        if pair.tier == "A":
            priority += 5

        return ScreenResult(
            symbol=pair.symbol,
            passed=passed,
            reasons=reasons,
            priority_score=priority,
        )

    def _tighten(self, results: list[ScreenResult]) -> list[ScreenResult]:
        """
        If too many pairs passed, keep only the highest-priority ones.
        Watchlist always survives tightening.
        """
        max_fwd = self.cfg.get("max_screened_pairs", 20)
        passed = [r for r in results if r.passed]
        failed = [r for r in results if not r.passed]

        # Sort passed by priority, always keep watchlist
        watchlist_passed = [r for r in passed if "Watchlist" in " ".join(r.reasons)]
        other_passed = [r for r in passed if "Watchlist" not in " ".join(r.reasons)]
        other_passed.sort(key=lambda r: -r.priority_score)

        slots_left = max(max_fwd - len(watchlist_passed), 0)
        trimmed = watchlist_passed + other_passed[:slots_left]

        # Mark trimmed-out as failed
        trimmed_syms = {r.symbol for r in trimmed}
        for r in passed:
            if r.symbol not in trimmed_syms:
                r.passed = False
                r.reasons.append("Trimmed: too many candidates")
                failed.append(r)

        logger.debug(f"Screener tightened: {len(passed)} → {len(trimmed)} after noise reduction")
        return trimmed + failed

    def set_cooldown(self, symbol: str, hours: float = 0.5):
        """Prevent a symbol from passing screen for N hours."""
        self._cooldowns[symbol] = time.time() + hours * 3600
