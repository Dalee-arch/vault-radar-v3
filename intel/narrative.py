"""
Sector and narrative tagging.
Tags tokens with their sector/narrative for context.
"""

from typing import Optional

# Sector → tokens mapping (expand as needed)
SECTOR_MAP: dict[str, list[str]] = {
    "AI": ["RENDER", "TAO", "FET", "AGIX", "OCEAN", "NMR", "CTXC", "ALT"],
    "DeFi": ["AAVE", "UNI", "CRV", "MKR", "COMP", "SNX", "BAL", "SUSHI", "GMX", "DYDX"],
    "L1": ["SOL", "AVAX", "NEAR", "APT", "SUI", "INJ", "SEI", "TIA"],
    "L2": ["ARB", "OP", "MATIC", "MANTA", "ZKSYNC", "BASE"],
    "DEX": ["JUP", "JTO", "ORCA", "RAY"],
    "Gaming": ["AXS", "SAND", "MANA", "IMX", "BEAM", "RONIN"],
    "RWA": ["ONDO", "TRU", "MPL", "CFG"],
    "BTC Ecosystem": ["STX", "ORDI", "SATS", "RATS", "RUNE"],
    "Infrastructure": ["LINK", "BAND", "API3", "PYTH", "SUPRA"],
    "Social": ["DESO", "LPT", "MASK"],
    "Exchange": ["BNB", "OKB", "HT", "KCS"],
    "Liquid Staking": ["LDO", "RPL", "SFRXETH", "ANKR", "FXS"],
    "Privacy": ["XMR", "ZEC", "SCRT", "ROSE"],
    "Meme": ["DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI"],
}

# Reverse map: symbol → sector
_SYMBOL_TO_SECTOR: dict[str, str] = {}
for sector, symbols in SECTOR_MAP.items():
    for sym in symbols:
        _SYMBOL_TO_SECTOR[sym] = sector


def get_sector(symbol: str) -> Optional[str]:
    """Return sector for a symbol, e.g. 'AI' for RENDER."""
    base = symbol.replace("USDT", "").upper()
    return _SYMBOL_TO_SECTOR.get(base)


def get_sector_peers(symbol: str) -> list[str]:
    """Return other tokens in the same sector."""
    sector = get_sector(symbol)
    if not sector:
        return []
    base = symbol.replace("USDT", "").upper()
    return [s for s in SECTOR_MAP[sector] if s != base]


def tag_narrative(symbol: str) -> str:
    """Return a short narrative tag for display."""
    sector = get_sector(symbol)
    if sector:
        return f"[{sector}]"
    return ""
