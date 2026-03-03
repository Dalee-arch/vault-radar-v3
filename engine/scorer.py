"""
Setup Scorer — final ranking, deduplication, lifecycle management.

Takes all analyzer outputs and produces the final ranked list.
Max 5 setups surfaced per scan. Dedup is absolute.
"""

import logging
import time
from typing import Optional

from engine.analyzer import AnalysisResult, TradeSetup
from engine.regime import RegimeState

logger = logging.getLogger(__name__)

# Override events that bypass cooldown
COOLDOWN_OVERRIDE_EVENTS = {
    "new_bos",
    "price_at_level",
    "volume_spike_300pct",
}


class SetupScorer:
    """
    Scores, deduplicates, and ranks setups from analyzer outputs.
    Manages the per-symbol cooldown to prevent repeat alerts.
    """

    def __init__(self, config: dict):
        self.cfg = config
        self._symbol_last_alert: dict[str, float] = {}  # symbol → last alert timestamp
        self._symbol_last_setup: dict[str, str] = {}    # symbol → last strategy_tag

    def score_and_rank(
        self,
        analysis_results: list[AnalysisResult],
        regime: RegimeState,
        store=None,  # SignalStore for cooldown check (async — checked in main)
        cooldown_override_symbols: Optional[set] = None,
    ) -> tuple[list[TradeSetup], list[AnalysisResult]]:
        """
        Process analysis results into ranked setups and watch list.

        Returns:
            (setups, watches) — both lists sorted by priority
        """
        max_setups = self.cfg.get("max_setups_per_scan", 5)
        cooldown_hours = self.cfg.get("same_symbol_cooldown_hours", 4)
        override_symbols = cooldown_override_symbols or set()

        setups: list[TradeSetup] = []
        watches: list[AnalysisResult] = []

        for result in analysis_results:
            # --- Regime hard stop ---
            if regime.is_risk_off and result.symbol != "BTCUSDT":
                logger.debug(f"Suppressed {result.symbol}: RISK_OFF regime")
                continue

            if not result.setup:
                if result.watch_list:
                    watches.append(result)
                continue

            setup = result.setup

            # Apply regime modifier to confidence
            adjusted_conf = round(setup.confidence * regime.alt_modifier)
            if adjusted_conf < self.cfg.get("min_setup_confidence", 55):
                logger.debug(
                    f"Suppressed {result.symbol}: confidence {adjusted_conf} below threshold"
                )
                continue

            # --- Deduplication ---
            last_alert_time = self._symbol_last_alert.get(setup.symbol, 0)
            in_cooldown = (time.time() - last_alert_time) < (cooldown_hours * 3600)

            if in_cooldown and setup.symbol not in override_symbols:
                # Check if setup meaningfully changed
                last_tag = self._symbol_last_setup.get(setup.symbol, "")
                if setup.strategy_tag == last_tag:
                    logger.debug(f"Dedup: {result.symbol} in cooldown, same setup")
                    continue
                else:
                    logger.info(f"Cooldown bypass: {result.symbol} strategy changed ({setup.strategy_tag})")

            setup.confidence = adjusted_conf
            setups.append(setup)

        # --- Rank: confidence desc ---
        setups.sort(key=lambda s: -s.confidence)

        # --- Apply max cap ---
        if len(setups) > max_setups:
            logger.info(f"Scorer: capped {len(setups)} → {max_setups} setups (max_setups_per_scan)")
            setups = setups[:max_setups]

        # --- Update cooldown timestamps ---
        for setup in setups:
            self._symbol_last_alert[setup.symbol] = time.time()
            self._symbol_last_setup[setup.symbol] = setup.strategy_tag

        # --- Rank watches ---
        watches.sort(key=lambda r: -(r.volume.rvol_pct if r.volume else 0))

        logger.info(
            f"Scorer: {len(analysis_results)} analyzed → {len(setups)} setups, {len(watches)} watches"
        )
        return setups, watches

    def check_triggered(
        self,
        setups: list[TradeSetup],
        current_prices: dict[str, float],
    ) -> list[str]:
        """
        Check if any active setup's price entered the entry zone.
        Returns list of signal_ids that were triggered.
        """
        triggered = []
        for setup in setups:
            price = current_prices.get(setup.symbol)
            if price and len(setup.entry_zone) == 2:
                if setup.entry_zone[0] <= price <= setup.entry_zone[1]:
                    triggered.append(setup.symbol)
                    logger.info(f"TRIGGERED: {setup.symbol} price ${price:.4g} entered entry zone")
        return triggered

    def mark_cooldown_override(
        self,
        symbol: str,
        event: str,
    ) -> bool:
        """Flag a symbol for cooldown bypass on next scan."""
        if event in COOLDOWN_OVERRIDE_EVENTS:
            self._symbol_last_alert[symbol] = 0  # reset cooldown
            logger.info(f"Cooldown override for {symbol}: {event}")
            return True
        return False
