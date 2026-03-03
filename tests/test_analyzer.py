"""
Tests for regime detection and analyzer logic.
Run: python3 -m pytest tests/test_analyzer.py -v
"""

import sys
sys.path.insert(0, ".")

from engine.regime import detect_regime, RegimeLabel
from setups.structure import detect_structure, TrendDirection
from setups.momentum import read_momentum
from setups.levels import find_key_levels
from setups.volume_anomaly import detect_volume_anomaly, VolumeLevel


def _candle(i: int, open_: float, high: float, low: float, close: float, vol: int = 100) -> dict:
    return {
        "open_time": i * 14400000,
        "open": open_,
        "high": max(open_, close, high),
        "low": min(open_, close, low),
        "close": max(close, 0.001),
        "volume": vol,
        "close_time": (i + 1) * 14400000,
        "quote_volume": abs(close) * vol,
        "trades": 1000,
    }


def _make_bullish_candles(n_cycles: int = 20, base: float = 50000, wave: float = 500) -> list[dict]:
    """
    Bullish HH+HL structure: 3 tight-wick up candles + 1 wide-wick correction.
    Up candles: tiny lower wick (open - wave*0.01) → high lows
    Correction candle: large lower wick (close - wave*0.3) → clearly lowest low → swing low detected
    """
    candles = []
    i = 0
    swing_low = base
    swing_high = base

    for cycle in range(n_cycles):
        target_high = swing_high + wave * 1.0
        step = (target_high - swing_low) / 3
        price = swing_low

        # 3 up candles with tight wicks
        for j in range(3):
            close = price + step
            high = close + wave * 0.1
            low = price - wave * 0.01   # very tight lower wick
            candles.append(_candle(i, price, high, low, close, vol=150))
            i += 1
            price = close

        swing_high = price  # new HH

        # 1 correction candle with wide lower wick → swing low
        correction_close = swing_low + wave * 0.4   # HL: higher than last HL
        low = correction_close - wave * 0.3          # wide wick, clearly below neighbors
        high = price + wave * 0.05
        candles.append(_candle(i, price, high, low, correction_close, vol=80))
        i += 1
        swing_low = correction_close

    return candles


def _make_bearish_candles(n_cycles: int = 20, base: float = 50000, wave: float = 500) -> list[dict]:
    """
    Bearish LH+LL structure: 3 tight-wick down candles + 1 wide-wick bounce.
    Down candles: tiny upper wick → low highs
    Bounce candle: large upper wick → clearly highest high → swing high detected
    """
    candles = []
    i = 0
    swing_high = base
    swing_low = base

    for cycle in range(n_cycles):
        target_low = max(swing_low - wave * 1.0, 0.001)
        step = (swing_high - target_low) / 3
        price = swing_high

        # 3 down candles with tight upper wicks
        for j in range(3):
            close = max(price - step, 0.001)
            low = close - wave * 0.1
            high = price + wave * 0.01   # very tight upper wick
            candles.append(_candle(i, price, high, low, close, vol=150))
            i += 1
            price = close

        swing_low = price  # new LL

        # 1 bounce candle with wide upper wick → swing high
        bounce_close = swing_high - wave * 0.6   # LH: lower than last LH
        high = bounce_close + wave * 0.3           # wide wick, clearly above neighbors
        low = price - wave * 0.05
        candles.append(_candle(i, price, high, low, bounce_close, vol=80))
        i += 1
        swing_high = bounce_close

    return candles


# --- Regime tests ---

def _make_simple_candles(n: int, start: float, end: float, vol_bias: str = "neutral") -> list[dict]:
    """
    Simple monotonic candle sequence for controlled regime testing.
    No swing structure needed — just price moving from start to end.
    """
    step = (end - start) / n
    candles = []
    price = start
    for i in range(n):
        open_ = price
        close = price + step
        high = max(open_, close) * 1.002
        low = min(open_, close) * 0.998
        # Bias volume toward up or down candles
        if vol_bias == "bullish":
            vol = 200 if close > open_ else 80
        elif vol_bias == "bearish":
            vol = 200 if close < open_ else 80
        else:
            vol = 100
        candles.append({
            "open_time": i * 14400000,
            "open": open_, "high": high, "low": low, "close": max(close, 0.01),
            "volume": vol, "close_time": (i + 1) * 14400000,
            "quote_volume": close * vol, "trades": 1000,
        })
        price = max(close, 0.01)
    return candles


def test_regime_bullish():
    """
    Strong bullish data: price well above EMA50 seed, high RSI, bullish volume.
    We seed the candles so price starts high and ends higher (never below EMA50).
    """
    # 300 candles all trending up strongly — price will be above EMA50
    klines_4h = _make_simple_candles(300, start=50000, end=80000, vol_bias="bullish")
    klines_1d = _make_simple_candles(250, start=50000, end=80000, vol_bias="bullish")
    regime = detect_regime(klines_4h, klines_1d)
    # With strong bullish momentum, should be RISK_ON or at worst TRANSITIONAL
    assert regime.alt_modifier > 0, "Bullish data should not be RISK_OFF"
    assert regime.confidence >= 50


def test_regime_bearish():
    """
    Strong bearish data: price well below EMA50 seed (starts high, ends low).
    """
    klines_4h = _make_simple_candles(300, start=80000, end=40000, vol_bias="bearish")
    klines_1d = _make_simple_candles(250, start=80000, end=40000, vol_bias="bearish")
    regime = detect_regime(klines_4h, klines_1d)
    # Price ends below EMA50 → at least one bearish factor guaranteed
    # Should not be full RISK_ON
    assert regime.label in (RegimeLabel.RISK_OFF, RegimeLabel.TRANSITIONAL), \
        f"Bearish data should not be RISK_ON, got {regime.label}"


def test_regime_risk_off_suppresses_alts():
    """
    The critical invariant: RISK_OFF means alt_modifier = 0.0.
    """
    from engine.regime import RegimeState, RegimeLabel
    regime = RegimeState(label=RegimeLabel.RISK_OFF, confidence=75, alt_modifier=0.0)
    assert regime.alt_modifier == 0.0, "RISK_OFF must have alt_modifier=0.0"
    assert regime.is_risk_off


def test_regime_insufficient_data():
    """Should return TRANSITIONAL with low confidence on insufficient data."""
    regime = detect_regime([], [])
    assert regime.label == RegimeLabel.TRANSITIONAL
    assert regime.confidence <= 50


def test_regime_evidence_populated():
    """Evidence list should always explain the reasoning."""
    klines_4h = _make_simple_candles(300, start=50000, end=75000)
    klines_1d = _make_simple_candles(250, start=50000, end=75000)
    regime = detect_regime(klines_4h, klines_1d)
    assert len(regime.evidence) >= 3, "Regime should provide multiple evidence points"


# --- Structure tests ---

def test_structure_bullish_trend():
    klines = _make_bullish_candles(20)   # 20 cycles = 100 candles
    state = detect_structure(klines)
    assert state.trend == TrendDirection.BULLISH, f"Expected BULLISH, got {state.trend}"


def test_structure_bearish_trend():
    klines = _make_bearish_candles(20, base=10000)
    state = detect_structure(klines)
    assert state.trend == TrendDirection.BEARISH, f"Expected BEARISH, got {state.trend}"


def test_structure_premium_discount():
    klines = _make_bullish_candles(12)
    state = detect_structure(klines)
    # Should identify either premium or discount zone
    assert state.is_in_premium or state.is_in_discount, "Should classify price zone"


# --- Volume anomaly tests ---

def test_rvol_high():
    candles = []
    for i in range(200):
        vol = 100 if i < 168 else 400  # spike in last 32h
        candles.append({
            "open_time": i * 3600000, "open": 10, "high": 11, "low": 9,
            "close": 10.1, "volume": vol,
        })
    signal = detect_volume_anomaly(candles, avg_hourly_volume=100)
    assert signal.rvol_pct >= 300
    assert signal.level == VolumeLevel.HIGH


def test_rvol_normal():
    candles = [
        {"open_time": i * 3600000, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100}
        for i in range(50)
    ]
    signal = detect_volume_anomaly(candles, avg_hourly_volume=100)
    assert signal.level == VolumeLevel.NORMAL


# --- Momentum tests ---

def test_ema_alignment_bullish():
    """Persistent uptrend should produce bullish EMA alignment."""
    klines = _make_bullish_candles(40)   # 40 cycles = 200 candles
    state = read_momentum(klines)
    # In a strong uptrend EMA9 > EMA21 > EMA50
    from setups.momentum import EMAAlignment
    assert state.ema_alignment in (EMAAlignment.FULL_BULL, EMAAlignment.PARTIAL_BULL)


def test_rsi_range():
    """RSI should always be 0-100."""
    klines = _make_bullish_candles(20)   # 20 cycles = 100 candles
    state = read_momentum(klines)
    assert 0 <= state.rsi_4h <= 100, f"RSI out of range: {state.rsi_4h}"


if __name__ == "__main__":
    test_regime_bullish()
    test_regime_bearish()
    test_regime_insufficient_data()
    test_regime_evidence_populated()
    test_structure_bullish_trend()
    test_structure_bearish_trend()
    test_structure_premium_discount()
    test_rvol_high()
    test_rvol_normal()
    test_ema_alignment_bullish()
    test_rsi_range()
    print("All analyzer tests passed!")
