"""
Tests for the scorer and deduplication logic.
Run: python3 -m pytest tests/test_scorer.py -v
"""

import sys
import time
sys.path.insert(0, ".")

from engine.scorer import SetupScorer
from engine.regime import RegimeState, RegimeLabel
from engine.analyzer import AnalysisResult, TradeSetup, ConfidenceBreakdown
from setups.structure import StructureState, TrendDirection, StructureEvent
from setups.momentum import MomentumState, EMAAlignment
from setups.volume_anomaly import VolumeSignal, VolumeLevel
from setups.divergence import DivergenceSignal, DivergenceType


def _make_regime(label: RegimeLabel, modifier: float) -> RegimeState:
    return RegimeState(label=label, confidence=80, alt_modifier=modifier)


def _make_setup(symbol: str, confidence: int = 70, direction: str = "LONG") -> TradeSetup:
    return TradeSetup(
        symbol=symbol,
        direction=direction,
        strategy_tag="OB Retest",
        entry_zone=[10.0, 10.5],
        stop_loss=9.5,
        targets=[11.5, 12.0, 13.0],
        risk_reward=2.0,
        timeframe="4H",
        structure="Bullish",
        confidence=confidence,
        breakdown=ConfidenceBreakdown(structure=15, level=15, momentum=15, volume=12, regime=13),
        current_price=10.2,
        tier="SETUP" if confidence >= 65 else "WATCH",
    )


def _make_analysis_result(symbol: str, confidence: int = 70) -> AnalysisResult:
    """Create a minimal AnalysisResult with a setup attached."""
    setup = _make_setup(symbol, confidence)

    structure = StructureState(
        trend=TrendDirection.BULLISH,
        last_event=StructureEvent.BOS_BULLISH,
        description="Bullish BOS",
    )
    momentum = MomentumState(
        rsi_4h=55, rsi_1h=52,
        ema9=10.3, ema21=10.1, ema50=9.9,
        ema_alignment=EMAAlignment.FULL_BULL,
        rsi_divergence=False, rsi_divergence_type="none",
        volume_bias="bullish", volume_bias_ratio=1.4,
        is_overbought=False, is_oversold=False,
        momentum_score=14,
    )
    volume = VolumeSignal(
        rvol_pct=220, level=VolumeLevel.ELEVATED,
        is_ramp=False, is_pocket_pivot=False,
        avg_hourly_volume=1000, current_volume=2200,
        description="RVOL 220%",
    )
    regime = _make_regime(RegimeLabel.RISK_ON, 1.0)

    result = AnalysisResult(
        symbol=symbol,
        current_price=10.2,
        structure=structure,
        levels=[],
        momentum=momentum,
        volume=volume,
        divergence=None,
        regime=regime,
        setup=setup,
    )
    return result


# --- Tests ---

def test_max_setups_capped():
    """Should never surface more than max_setups_per_scan."""
    cfg = {"max_setups_per_scan": 3, "min_setup_confidence": 55, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.RISK_ON, 1.0)

    results = [_make_analysis_result(f"TOK{i}USDT", 70) for i in range(10)]
    setups, _ = scorer.score_and_rank(results, regime)
    assert len(setups) <= 3, f"Expected ≤3 setups, got {len(setups)}"


def test_risk_off_suppresses_alts():
    """RISK_OFF should suppress all alt setups."""
    cfg = {"max_setups_per_scan": 5, "min_setup_confidence": 55, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.RISK_OFF, 0.0)

    results = [_make_analysis_result("RENDERUSDT", 80)]
    setups, _ = scorer.score_and_rank(results, regime)
    assert len(setups) == 0, "RISK_OFF should suppress all alt setups"


def test_deduplication():
    """Same symbol should not alert twice within cooldown window."""
    cfg = {"max_setups_per_scan": 5, "min_setup_confidence": 55, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.RISK_ON, 1.0)

    result = _make_analysis_result("RENDERUSDT", 75)

    # First scan
    setups1, _ = scorer.score_and_rank([result], regime)
    assert len(setups1) == 1, "First scan should surface the setup"

    # Second scan immediately (same setup)
    setups2, _ = scorer.score_and_rank([result], regime)
    assert len(setups2) == 0, "Duplicate should be suppressed by cooldown"


def test_confidence_sorting():
    """Higher confidence should rank first."""
    cfg = {"max_setups_per_scan": 5, "min_setup_confidence": 55, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.RISK_ON, 1.0)

    results = [
        _make_analysis_result("AAVEUSDT", 60),
        _make_analysis_result("SOLUSDT", 85),
        _make_analysis_result("INJUSDT", 72),
    ]
    setups, _ = scorer.score_and_rank(results, regime)
    confidences = [s.confidence for s in setups]
    assert confidences == sorted(confidences, reverse=True), "Should be sorted by confidence desc"


def test_below_threshold_excluded():
    """Setups below min_setup_confidence should be excluded."""
    cfg = {"max_setups_per_scan": 5, "min_setup_confidence": 65, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.RISK_ON, 1.0)

    results = [_make_analysis_result("WEAKUSDT", 50)]
    setups, _ = scorer.score_and_rank(results, regime)
    assert len(setups) == 0, "Below-threshold setup should be excluded"


def test_transitional_halves_confidence():
    """TRANSITIONAL regime should halve confidence (alt_modifier=0.5)."""
    cfg = {"max_setups_per_scan": 5, "min_setup_confidence": 55, "same_symbol_cooldown_hours": 4}
    scorer = SetupScorer(cfg)
    regime = _make_regime(RegimeLabel.TRANSITIONAL, 0.5)

    # Setup with confidence 80 → halved to 40 → below threshold → excluded
    results = [_make_analysis_result("RENDERUSDT", 80)]
    results[0].setup.confidence = 80
    setups, _ = scorer.score_and_rank(results, regime)
    # 80 * 0.5 = 40, below threshold of 55 → excluded
    assert len(setups) == 0, "After halving, 80→40 should fall below threshold"


if __name__ == "__main__":
    test_max_setups_capped()
    test_risk_off_suppresses_alts()
    test_deduplication()
    test_confidence_sorting()
    test_below_threshold_excluded()
    test_transitional_halves_confidence()
    print("All scorer tests passed!")
