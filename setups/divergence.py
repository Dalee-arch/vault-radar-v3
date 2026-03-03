"""
BTC decorrelation analysis: detect tokens moving independently from BTC.
Pure functions — data in, signal out. No state.
"""

from dataclasses import dataclass
from enum import Enum


class DivergenceType(str, Enum):
    DECORRELATED = "DECORRELATED"       # low correlation — catalyst driven
    DIVERGENT_BULLISH = "DIVERGENT"     # token up while BTC down
    DIVERGENT_BEARISH = "DIVERGING_WEAK"  # token down while BTC up (weakness)
    LEVERAGED_BETA = "LEVERAGED_BETA"   # moving same direction but amplified
    CORRELATED = "CORRELATED"           # normal BTC-linked movement


@dataclass
class DivergenceSignal:
    divergence_type: DivergenceType
    correlation_24h: float      # -1 to 1
    asset_return_24h: float     # % return
    btc_return_24h: float       # % return
    is_notable: bool            # worth flagging
    description: str


def _rolling_returns(klines: list[dict], periods: int) -> list[float]:
    """Compute period-over-period returns (as fractions) from klines."""
    closes = [k["close"] for k in klines]
    if len(closes) < 2:
        return []
    returns = []
    for i in range(1, len(closes)):
        r = (closes[i] - closes[i - 1]) / closes[i - 1] if closes[i - 1] != 0 else 0
        returns.append(r)
    return returns[-periods:] if len(returns) >= periods else returns


def _pearson_correlation(x: list[float], y: list[float]) -> float:
    """Pearson correlation coefficient between two equal-length lists."""
    n = len(x)
    if n < 3 or len(y) != n:
        return 0.0

    mx = sum(x) / n
    my = sum(y) / n

    num = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y))
    denom_x = sum((xi - mx) ** 2 for xi in x) ** 0.5
    denom_y = sum((yi - my) ** 2 for yi in y) ** 0.5

    if denom_x == 0 or denom_y == 0:
        return 0.0
    return num / (denom_x * denom_y)


def check_btc_divergence(
    asset_klines_1h: list[dict],
    btc_klines_1h: list[dict],
    lookback_hours: int = 24,
) -> DivergenceSignal:
    """
    Detect whether an asset is moving independently from BTC.

    Logic:
    - Compute hourly returns for asset and BTC over last 24 hours
    - Measure Pearson correlation
    - Classify relationship type
    - Flag notable divergences

    Notable if:
    - Asset moving >3% opposite to BTC direction
    - Correlation < 0.3 (decorrelated)
    - Asset moving >5% in same direction as BTC (leveraged beta)
    """
    if not asset_klines_1h or not btc_klines_1h:
        return DivergenceSignal(
            divergence_type=DivergenceType.CORRELATED,
            correlation_24h=0.5,
            asset_return_24h=0.0,
            btc_return_24h=0.0,
            is_notable=False,
            description="Insufficient data",
        )

    # Align by length
    n = min(len(asset_klines_1h), len(btc_klines_1h), lookback_hours + 1)
    asset_klines = asset_klines_1h[-n:]
    btc_klines = btc_klines_1h[-n:]

    asset_returns = _rolling_returns(asset_klines, lookback_hours)
    btc_returns = _rolling_returns(btc_klines, lookback_hours)

    # Align lengths
    min_len = min(len(asset_returns), len(btc_returns))
    if min_len < 3:
        return DivergenceSignal(
            divergence_type=DivergenceType.CORRELATED,
            correlation_24h=0.5,
            asset_return_24h=0.0,
            btc_return_24h=0.0,
            is_notable=False,
            description="Too few data points",
        )

    asset_returns = asset_returns[-min_len:]
    btc_returns = btc_returns[-min_len:]

    # Compute correlation
    corr = _pearson_correlation(asset_returns, btc_returns)

    # 24h total returns
    asset_total = (
        (asset_klines[-1]["close"] - asset_klines[0]["close"]) / asset_klines[0]["close"] * 100
        if asset_klines[0]["close"] > 0
        else 0.0
    )
    btc_total = (
        (btc_klines[-1]["close"] - btc_klines[0]["close"]) / btc_klines[0]["close"] * 100
        if btc_klines[0]["close"] > 0
        else 0.0
    )

    # Classify
    is_notable = False
    description_parts = []

    if corr < 0.3:
        divergence_type = DivergenceType.DECORRELATED
        is_notable = True
        description_parts.append(f"Decorrelated from BTC (corr: {corr:.2f})")
    elif btc_total < -1.0 and asset_total > 3.0:
        divergence_type = DivergenceType.DIVERGENT_BULLISH
        is_notable = True
        description_parts.append(
            f"Divergent: BTC {btc_total:+.1f}%, asset {asset_total:+.1f}% — catalyst likely"
        )
    elif btc_total > 1.0 and asset_total < -3.0:
        divergence_type = DivergenceType.DIVERGENT_BEARISH
        is_notable = True
        description_parts.append(
            f"Weakness: BTC {btc_total:+.1f}%, asset {asset_total:+.1f}% — underperforming"
        )
    elif abs(asset_total) > abs(btc_total) * 2 and abs(asset_total) > 5.0:
        divergence_type = DivergenceType.LEVERAGED_BETA
        is_notable = abs(asset_total) > 8.0  # only notable if very amplified
        description_parts.append(
            f"Leveraged beta: {asset_total:+.1f}% vs BTC {btc_total:+.1f}% (higher risk)"
        )
    else:
        divergence_type = DivergenceType.CORRELATED
        description_parts.append(f"Normal BTC correlation ({corr:.2f})")

    description_parts.append(f"24h: asset {asset_total:+.1f}% | BTC {btc_total:+.1f}%")
    description = " | ".join(description_parts)

    return DivergenceSignal(
        divergence_type=divergence_type,
        correlation_24h=corr,
        asset_return_24h=asset_total,
        btc_return_24h=btc_total,
        is_notable=is_notable,
        description=description,
    )
