"""
SQLite signal store: signal history, alert cooldowns, scan metadata.
Tracks full setup lifecycle: ACTIVE → TRIGGERED → EXPIRED.
"""

import asyncio
import json
import logging
import time
from dataclasses import asdict
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)

DB_PATH = "vault_radar.db"


class SignalStore:
    """Persistent store for signals, cooldowns, and scan history."""

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()

    async def init(self):
        self._db = await aiosqlite.connect(self.db_path)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")

        await self._db.executescript("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id TEXT UNIQUE NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                strategy_tag TEXT NOT NULL,
                confidence INTEGER NOT NULL,
                confidence_breakdown TEXT,
                tier TEXT NOT NULL,
                entry_zone TEXT NOT NULL,
                stop_loss REAL NOT NULL,
                targets TEXT NOT NULL,
                risk_reward REAL,
                structure TEXT,
                evidence TEXT,
                why_now TEXT,
                invalidation TEXT,
                regime_label TEXT,
                regime_confidence INTEGER,
                rvol_pct REAL,
                status TEXT DEFAULT 'ACTIVE',
                created_at REAL NOT NULL,
                triggered_at REAL,
                expired_at REAL,
                dismissed_at REAL,
                dismiss_reason TEXT,
                sent_to_notion INTEGER DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_signals_symbol ON signals(symbol);
            CREATE INDEX IF NOT EXISTS idx_signals_status ON signals(status);
            CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at);

            CREATE TABLE IF NOT EXISTS scan_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_at REAL NOT NULL,
                duration_seconds REAL,
                pairs_scanned INTEGER,
                pairs_screened INTEGER,
                setups_found INTEGER,
                regime_label TEXT,
                regime_confidence INTEGER,
                api_weight_used INTEGER,
                errors TEXT
            );

            CREATE TABLE IF NOT EXISTS alert_cooldowns (
                symbol TEXT NOT NULL,
                cooldown_until REAL NOT NULL,
                reason TEXT,
                PRIMARY KEY (symbol)
            );
        """)
        await self._db.commit()
        logger.debug(f"SignalStore initialized at {self.db_path}")

    async def close(self):
        if self._db:
            await self._db.close()

    # --- Signal management ---

    async def save_signal(self, setup, regime=None) -> str:
        """
        Persist a TradeSetup to the database.
        Returns the signal_id.
        """
        import hashlib
        # Deterministic ID based on symbol + entry zone + direction
        raw = f"{setup.symbol}:{setup.direction}:{setup.entry_zone}:{int(setup.current_price * 1000)}"
        signal_id = hashlib.sha256(raw.encode()).hexdigest()[:16]

        async with self._lock:
            # Check if this exact signal already exists
            async with self._db.execute(
                "SELECT id, status FROM signals WHERE signal_id = ?", (signal_id,)
            ) as cur:
                existing = await cur.fetchone()

            if existing:
                return signal_id  # Already stored

            breakdown_json = (
                json.dumps({
                    "structure": setup.breakdown.structure,
                    "level": setup.breakdown.level,
                    "momentum": setup.breakdown.momentum,
                    "volume": setup.breakdown.volume,
                    "regime": setup.breakdown.regime,
                })
                if setup.breakdown
                else None
            )

            await self._db.execute(
                """
                INSERT INTO signals
                    (signal_id, symbol, direction, strategy_tag, confidence,
                     confidence_breakdown, tier, entry_zone, stop_loss, targets,
                     risk_reward, structure, evidence, why_now, invalidation,
                     regime_label, regime_confidence, rvol_pct, status, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    signal_id,
                    setup.symbol,
                    setup.direction,
                    setup.strategy_tag,
                    setup.confidence,
                    breakdown_json,
                    setup.tier,
                    json.dumps(setup.entry_zone),
                    setup.stop_loss,
                    json.dumps(setup.targets),
                    setup.risk_reward,
                    setup.structure,
                    json.dumps(setup.evidence),
                    setup.why_now,
                    setup.invalidation,
                    regime.label.value if regime else None,
                    regime.confidence if regime else None,
                    None,  # rvol filled from signal metadata
                    "ACTIVE",
                    time.time(),
                ),
            )
            await self._db.commit()

        logger.info(f"Signal saved: {signal_id} | {setup.symbol} {setup.direction} conf:{setup.confidence}")
        return signal_id

    async def update_status(self, signal_id: str, status: str, reason: str = ""):
        """Update signal lifecycle status."""
        now = time.time()
        async with self._lock:
            if status == "TRIGGERED":
                await self._db.execute(
                    "UPDATE signals SET status=?, triggered_at=? WHERE signal_id=?",
                    (status, now, signal_id),
                )
            elif status == "EXPIRED":
                await self._db.execute(
                    "UPDATE signals SET status=?, expired_at=? WHERE signal_id=?",
                    (status, now, signal_id),
                )
            elif status == "DISMISSED":
                await self._db.execute(
                    "UPDATE signals SET status=?, dismissed_at=?, dismiss_reason=? WHERE signal_id=?",
                    (status, now, reason, signal_id),
                )
            else:
                await self._db.execute(
                    "UPDATE signals SET status=? WHERE signal_id=?",
                    (status, signal_id),
                )
            await self._db.commit()

    async def get_active_signals(self) -> list[dict]:
        """Fetch all ACTIVE signals."""
        async with self._lock:
            async with self._db.execute(
                """
                SELECT signal_id, symbol, direction, strategy_tag, confidence,
                       tier, entry_zone, stop_loss, targets, risk_reward,
                       structure, evidence, why_now, invalidation, created_at,
                       regime_label, regime_confidence
                FROM signals WHERE status='ACTIVE'
                ORDER BY created_at DESC
                """,
            ) as cur:
                rows = await cur.fetchall()

        return [
            {
                "signal_id": r[0],
                "symbol": r[1],
                "direction": r[2],
                "strategy_tag": r[3],
                "confidence": r[4],
                "tier": r[5],
                "entry_zone": json.loads(r[6]),
                "stop_loss": r[7],
                "targets": json.loads(r[8]),
                "risk_reward": r[9],
                "structure": r[10],
                "evidence": json.loads(r[11]) if r[11] else [],
                "why_now": r[12],
                "invalidation": r[13],
                "created_at": r[14],
                "regime_label": r[15],
                "regime_confidence": r[16],
            }
            for r in rows
        ]

    async def expire_old_signals(self, expiry_hours: float = 4.0):
        """Auto-expire signals older than expiry_hours."""
        cutoff = time.time() - expiry_hours * 3600
        async with self._lock:
            await self._db.execute(
                """
                UPDATE signals SET status='EXPIRED', expired_at=?
                WHERE status='ACTIVE' AND created_at < ?
                """,
                (time.time(), cutoff),
            )
            await self._db.commit()

    async def get_recent_signals(self, symbol: str, hours: float = 4.0) -> list[dict]:
        """Check if a symbol had a signal in the last N hours."""
        cutoff = time.time() - hours * 3600
        async with self._lock:
            async with self._db.execute(
                """
                SELECT signal_id, status, created_at, strategy_tag
                FROM signals
                WHERE symbol=? AND created_at > ?
                ORDER BY created_at DESC
                """,
                (symbol, cutoff),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {"signal_id": r[0], "status": r[1], "created_at": r[2], "strategy_tag": r[3]}
            for r in rows
        ]

    async def mark_notion_sent(self, signal_id: str):
        async with self._lock:
            await self._db.execute(
                "UPDATE signals SET sent_to_notion=1 WHERE signal_id=?",
                (signal_id,),
            )
            await self._db.commit()

    # --- Cooldowns ---

    async def set_cooldown(self, symbol: str, hours: float, reason: str = ""):
        until = time.time() + hours * 3600
        async with self._lock:
            await self._db.execute(
                "INSERT OR REPLACE INTO alert_cooldowns (symbol, cooldown_until, reason) VALUES (?,?,?)",
                (symbol, until, reason),
            )
            await self._db.commit()

    async def is_in_cooldown(self, symbol: str) -> bool:
        async with self._lock:
            async with self._db.execute(
                "SELECT cooldown_until FROM alert_cooldowns WHERE symbol=?",
                (symbol,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return False
        return row[0] > time.time()

    # --- Scan logging ---

    async def log_scan(
        self,
        duration: float,
        pairs_scanned: int,
        pairs_screened: int,
        setups_found: int,
        regime_label: str,
        regime_confidence: int,
        api_weight_used: int,
        errors: list[str] = None,
    ):
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO scan_log
                    (scan_at, duration_seconds, pairs_scanned, pairs_screened,
                     setups_found, regime_label, regime_confidence, api_weight_used, errors)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    time.time(),
                    duration,
                    pairs_scanned,
                    pairs_screened,
                    setups_found,
                    regime_label,
                    regime_confidence,
                    api_weight_used,
                    json.dumps(errors or []),
                ),
            )
            await self._db.commit()

    async def get_scan_stats(self, last_n: int = 10) -> list[dict]:
        async with self._lock:
            async with self._db.execute(
                """
                SELECT scan_at, duration_seconds, pairs_scanned, pairs_screened,
                       setups_found, regime_label, api_weight_used
                FROM scan_log ORDER BY scan_at DESC LIMIT ?
                """,
                (last_n,),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "scan_at": r[0],
                "duration": r[1],
                "pairs_scanned": r[2],
                "pairs_screened": r[3],
                "setups_found": r[4],
                "regime": r[5],
                "weight_used": r[6],
            }
            for r in rows
        ]

    async def count_alerts_today(self) -> int:
        start_of_day = time.time() - (time.time() % 86400)  # approx midnight UTC
        async with self._lock:
            async with self._db.execute(
                "SELECT COUNT(*) FROM signals WHERE created_at > ?",
                (start_of_day,),
            ) as cur:
                row = await cur.fetchone()
        return row[0] if row else 0
