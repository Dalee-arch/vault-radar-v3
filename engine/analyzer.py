"""
Deep Analyzer — the brain of Vault Radar.

Runs on 10-20 screened candidates. Combines all setup modules into a full
analysis and generates trade setups when multiple factors align.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from engine.regime import RegimeState, RegimeLabel
from setups.structure import detect_structure, StructureState, TrendDirection, StructureEvent
from setups.levels import find_key_levels, Level, LevelType, nearest_level
from setups.momentum import read_momentum, MomentumState
from setups.volume_anomaly import detect_volume_anomaly, VolumeSignal, VolumeLevel
from setups.divergence import check_btc_divergence, DivergenceSignal

logger = logging.getLogger(__name__)


@dataclass
class ConfidenceBreakdown:
    structure: int    # /25  — clean trend + clear structure
    level: int        # /25  — price at a quality level
    momentum: int     # /20  — RSI div + EMA + vol bias
    volume: int       # /15  — RVOL conviction
    regime: int       # /15  — regime alignment
    total: int = 0

    def __post_init__(self):
        self.total = self.structure + self.level + self.momentum + self.volume + self.regime

    def summary(self) -> str:
        return (
            f"Structure:{self.structure}/25 | "
            f"Level:{self.level}/25 | "
            f"Momentum:{self.momentum}/20 | "
            f"Volume:{self.volume}/15 | "
            f"Regime:{self.regime}/15"
        )


@dataclass
class TradeSetup:
    symbol: str
    direction: str                    # "LONG" | "SHORT" (SHORT = avoid/take profit for spot)
    strategy_tag: str                 # e.g. "OB Retest + RSI Divergence"
    entry_zone: list[float]           # [low, high]
    stop_loss: float
    targets: list[float]              # [T1, T2, T3]
    risk_reward: float                # to T1
    timeframe: str
    structure: str
    evidence: list[str] = field(default_factory=list)
    why_now: str = ""
    invalidation: str = ""
    age_minutes: int = 0
    confidence: int = 0
    breakdown: Optional[ConfidenceBreakdown] = None
    status: str = "ACTIVE"            # ACTIVE | TRIGGERED | EXPIRED
    current_price: float = 0.0
    tier: str = "SETUP"               # "SETUP" (>65) | "WATCH" (55-65)

    def format_entry(self) -> str:
        if len(self.entry_zone) == 2:
            return f"${self.entry_zone[0]:.4g}-${self.entry_zone[1]:.4g}"
        return f"${self.entry_zone[0]:.4g}"

    def is_triggered(self) -> bool:
        """Price entered the entry zone."""
        if len(self.entry_zone) < 2 or self.current_price <= 0:
            return False
        return self.entry_zone[0] <= self.current_price <= self.entry_zone[1]


@dataclass
class AnalysisResult:
    symbol: str
    current_price: float
    structure: StructureState
    levels: list[Level]
    momentum: MomentumState
    volume: VolumeSignal
    divergence: Optional[DivergenceSignal]
    regime: RegimeState
    setup: Optional[TradeSetup] = None    # None if no setup found
    watch_list: bool = False               # Interesting but no full setup
    watch_reason: str = ""
    analysis_error: str = ""              # Set if analysis partially failed


class DeepAnalyzer:
    """
    Runs full technical analysis on screened candidates.
    Generates trade setups when factors align.
    """

    def __init__(self, config: dict, min_setup_confidence: int = 55):
        self.cfg = config
        self.min_setup_confidence = min_setup_confidence
        self.min_actionable_confidence = config.get("min_actionable_confidence", 65)

    async def analyze(
        self,
        symbol: str,
        klines_4h: list[dict],
        klines_1h: list[dict],
        klines_15m: Optional[list[dict]],
        btc_klines_1h: Optional[list[dict]],
        regime: RegimeState,
        avg_hourly_volume: Optional[float] = None,
    ) -> AnalysisResult:
        """
        Full analysis for one symbol. Returns AnalysisResult with optional TradeSetup.
        """
        if not klines_4h or len(klines_4h) < 20:
            return AnalysisResult(
                symbol=symbol,
                current_price=0,
                structure=None,
                levels=[],
                momentum=None,
                volume=None,
                divergence=None,
                regime=regime,
                analysis_error="Insufficient 4H klines",
            )

        current_price = klines_4h[-1]["close"]
        errors = []

        # --- Structure assessment ---
        try:
            structure = detect_structure(klines_4h)
        except Exception as e:
            logger.warning(f"{symbol}: structure detection failed: {e}")
            structure = None
            errors.append(f"Structure failed: {e}")

        # --- Key levels ---
        try:
            levels = find_key_levels(klines_4h, klines_1h)
        except Exception as e:
            logger.warning(f"{symbol}: level detection failed: {e}")
            levels = []
            errors.append(f"Levels failed: {e}")

        # --- Momentum ---
        try:
            momentum = read_momentum(klines_4h, klines_1h)
        except Exception as e:
            logger.warning(f"{symbol}: momentum read failed: {e}")
            momentum = None
            errors.append(f"Momentum failed: {e}")

        # --- Volume ---
        try:
            volume = detect_volume_anomaly(klines_1h, avg_hourly_volume)
        except Exception as e:
            logger.warning(f"{symbol}: volume detection failed: {e}")
            volume = None
            errors.append(f"Volume failed: {e}")

        # --- BTC divergence ---
        divergence = None
        if btc_klines_1h and klines_1h:
            try:
                divergence = check_btc_divergence(klines_1h, btc_klines_1h)
            except Exception as e:
                logger.debug(f"{symbol}: divergence check failed: {e}")

        result = AnalysisResult(
            symbol=symbol,
            current_price=current_price,
            structure=structure,
            levels=levels,
            momentum=momentum,
            volume=volume,
            divergence=divergence,
            regime=regime,
            analysis_error="; ".join(errors) if errors else "",
        )

        # --- Generate setup if possible ---
        if regime.alt_modifier > 0 and structure and momentum and volume:
            setup = self._generate_setup(result)
            if setup:
                result.setup = setup
            else:
                # Check if it deserves WATCH status
                watch, reason = self._should_watch(result)
                result.watch_list = watch
                result.watch_reason = reason

        return result

    def _score_confidence(self, result: AnalysisResult, nearest_lv: Optional[Level]) -> ConfidenceBreakdown:
        """
        Score confidence with full breakdown.
        Each component has a max and contributes to transparent total.
        """
        structure = result.structure
        momentum = result.momentum
        volume = result.volume
        regime = result.regime

        # --- Structure /25 ---
        struct_score = 0
        if structure:
            if structure.trend != TrendDirection.RANGING:
                struct_score += 15  # clear trend
            if structure.last_event in (StructureEvent.BOS_BULLISH, StructureEvent.BOS_BEARISH):
                struct_score += 10  # confirmed BOS
            elif structure.last_event in (StructureEvent.CHOCH_BULLISH, StructureEvent.CHOCH_BEARISH):
                struct_score += 5   # CHoCH = potential reversal, lower conviction
        struct_score = min(struct_score, 25)

        # --- Level /25 ---
        level_score = 0
        if nearest_lv:
            if nearest_lv.distance_pct <= 0.5:
                level_score = 25  # price AT the level
            elif nearest_lv.distance_pct <= 1.5:
                level_score = 20
            elif nearest_lv.distance_pct <= 3.0:
                level_score = 15
            else:
                level_score = 5
            # Bonus for strong level types
            if nearest_lv.type in (LevelType.ORDER_BLOCK_BULL, LevelType.ORDER_BLOCK_BEAR):
                level_score = min(level_score + 5, 25)
            elif nearest_lv.type in (LevelType.EMA50, LevelType.EMA200):
                level_score = min(level_score + 3, 25)
        level_score = min(level_score, 25)

        # --- Momentum /20 ---
        momentum_score = min(momentum.momentum_score if momentum else 0, 20)

        # --- Volume /15 ---
        volume_score = 0
        if volume:
            if volume.level == VolumeLevel.HIGH:
                volume_score = 15
            elif volume.level == VolumeLevel.ELEVATED:
                volume_score = 10
            elif volume.level == VolumeLevel.MODERATE:
                volume_score = 6
            else:
                volume_score = 3
            if volume.is_pocket_pivot:
                volume_score = min(volume_score + 3, 15)
            if volume.is_ramp:
                volume_score = min(volume_score + 2, 15)

        # --- Regime /15 ---
        regime_score = round(15 * regime.alt_modifier)

        return ConfidenceBreakdown(
            structure=struct_score,
            level=level_score,
            momentum=momentum_score,
            volume=volume_score,
            regime=regime_score,
        )

    def _generate_setup(self, result: AnalysisResult) -> Optional[TradeSetup]:
        """
        Generate a trade setup if minimum confluence requirements are met.

        Minimum requirements (ALL must be true):
        a) 4H structure is clear (not ranging/choppy)
        b) Price is at or near a key level (within 5%)
        c) At least one momentum confirmation exists
        d) Volume is not dead (RVOL > normal)
        e) Regime allows it (alt_modifier > 0)
        """
        structure = result.structure
        momentum = result.momentum
        volume = result.volume
        regime = result.regime
        levels = result.levels
        current_price = result.current_price
        symbol = result.symbol

        # --- Minimum requirements check ---
        # a) Clear structure
        if structure.trend == TrendDirection.RANGING:
            return None

        # b) Nearby key level
        nearby_levels = [l for l in levels if l.distance_pct <= 5.0]
        if not nearby_levels:
            return None
        nearest_lv = nearby_levels[0]

        # c) Momentum confirmation
        has_momentum = (
            momentum.rsi_divergence
            or momentum.ema_alignment.value.startswith("Full")
            or momentum.volume_bias == "bullish"
            or momentum.momentum_score >= 10
        )
        if not has_momentum:
            return None

        # d) Volume not dead
        if volume.level == VolumeLevel.NORMAL and not volume.is_ramp:
            return None

        # e) Regime check
        if regime.alt_modifier == 0:
            return None

        # --- Score confidence ---
        breakdown = self._score_confidence(result, nearest_lv)
        confidence = min(round(breakdown.total * regime.alt_modifier + 0.5), 100)

        if confidence < self.min_setup_confidence:
            return None

        # --- Determine direction ---
        if structure.trend == TrendDirection.BULLISH:
            direction = "LONG"
        elif structure.trend == TrendDirection.BEARISH:
            direction = "SHORT"
        else:
            return None

        # --- Build entry zone from nearest level ---
        entry_zone = [nearest_lv.zone_low, nearest_lv.zone_high]

        # --- Stop loss: distance from level used as ATR proxy ---
        # Use level size * 2 as buffer, minimum 1.5% of price
        level_size = nearest_lv.zone_high - nearest_lv.zone_low
        atr_proxy = max(level_size * 2, current_price * 0.015)  # min 1.5% stop

        if direction == "LONG":
            stop_loss = round(nearest_lv.zone_low - atr_proxy, 6)
            # Targets: T1 at next resistance or R:R of 2:1, T2 at 3:1, T3 at 5:1
            risk = current_price - stop_loss
            t1 = current_price + risk * 2
            t2 = current_price + risk * 3
            t3 = current_price + risk * 5
        else:  # SHORT
            stop_loss = round(nearest_lv.zone_high + atr_proxy, 6)
            risk = stop_loss - current_price
            t1 = current_price - risk * 2
            t2 = current_price - risk * 3
            t3 = current_price - risk * 5

        if risk <= 0:
            return None

        rr = round(abs(t1 - current_price) / abs(risk), 1) if risk > 0 else 0

        # --- Build evidence list ---
        evidence = []
        evidence.append(f"4H structure: {structure.description}")
        evidence.append(f"Key level: {nearest_lv.description}")
        for sig in momentum.signals[:3]:
            evidence.append(sig)
        if volume.level != VolumeLevel.NORMAL:
            evidence.append(f"Volume: {volume.description}")
        evidence.append(f"BTC regime: {regime.summary()}")

        if result.divergence and result.divergence.is_notable:
            evidence.append(f"BTC divergence: {result.divergence.description}")

        # --- Strategy tag ---
        tags = []
        if nearest_lv.type in (LevelType.ORDER_BLOCK_BULL, LevelType.ORDER_BLOCK_BEAR):
            tags.append("OB Retest")
        elif nearest_lv.type in (LevelType.FVG_BULL, LevelType.FVG_BEAR):
            tags.append("FVG Fill")
        elif nearest_lv.type == LevelType.EMA50:
            tags.append("EMA50 Bounce")
        elif nearest_lv.type == LevelType.EMA200:
            tags.append("EMA200 Bounce")
        elif nearest_lv.type in (LevelType.EQUAL_LOWS, LevelType.EQUAL_HIGHS):
            tags.append("Liquidity Sweep")
        else:
            tags.append("Level Test")

        if momentum.rsi_divergence:
            tags.append(f"RSI {momentum.rsi_divergence_type.title()} Div")
        if volume.level in (VolumeLevel.HIGH, VolumeLevel.ELEVATED):
            tags.append("Volume Anomaly")

        strategy_tag = " + ".join(tags) if tags else "Structure Play"

        # --- Why now ---
        why_parts = []
        if volume.level in (VolumeLevel.HIGH, VolumeLevel.ELEVATED):
            why_parts.append(f"Volume spike {volume.rvol_pct:.0f}% of normal")
        if result.divergence and result.divergence.is_notable:
            why_parts.append("Decorrelated from BTC move")
        if structure.last_event != StructureEvent.NONE:
            why_parts.append(f"Recent {structure.last_event.value}")
        why_now = " + ".join(why_parts) if why_parts else "Price at key structural level"

        # --- Invalidation ---
        if direction == "LONG":
            invalidation = f"4H close below ${stop_loss:.4g} invalidates bullish structure"
        else:
            invalidation = f"4H close above ${stop_loss:.4g} invalidates bearish structure"

        tier = "SETUP" if confidence >= self.min_actionable_confidence else "WATCH"

        return TradeSetup(
            symbol=symbol,
            direction=direction,
            strategy_tag=strategy_tag,
            entry_zone=entry_zone,
            stop_loss=stop_loss,
            targets=[t1, t2, t3],
            risk_reward=rr,
            timeframe="4H",
            structure=structure.description,
            evidence=evidence,
            why_now=why_now,
            invalidation=invalidation,
            confidence=confidence,
            breakdown=breakdown,
            current_price=current_price,
            tier=tier,
        )

    def _should_watch(self, result: AnalysisResult) -> tuple[bool, str]:
        """
        Determine if a result deserves WATCH status (interesting but missing confluence).
        Returns (should_watch, reason).
        """
        structure = result.structure
        levels = result.levels
        volume = result.volume

        reasons = []

        # Approaching a key level but not there yet
        nearby = [l for l in levels if l.distance_pct <= 8.0]
        if nearby:
            reasons.append(f"Approaching {nearby[0].type.value} at {nearby[0].distance_pct:.1f}% away")

        # Volume is elevated but structure not confirmed
        if volume and volume.level in (VolumeLevel.ELEVATED, VolumeLevel.HIGH):
            reasons.append(f"Volume anomaly: {volume.rvol_pct:.0f}% of average")

        # BTC divergence detected
        if result.divergence and result.divergence.is_notable:
            reasons.append(result.divergence.description)

        if reasons:
            return True, " | ".join(reasons)
        return False, ""
