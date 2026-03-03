"""
Desktop notifications for actionable setups.
Rate-limited to prevent notification spam.
"""

import logging
import time
from collections import deque
from typing import Optional

logger = logging.getLogger(__name__)


class AlertManager:
    """Rate-limited desktop notification system."""

    def __init__(self, config: dict):
        self.cfg = config
        self.desktop_enabled = config.get("desktop", True)
        self.max_per_hour = config.get("max_per_hour", 5)
        self._sent_times: deque = deque(maxlen=100)
        self._notifier = None
        self._init_notifier()

    def _init_notifier(self):
        if not self.desktop_enabled:
            return
        try:
            from desktop_notifier import DesktopNotifier
            self._notifier = DesktopNotifier(app_name="Vault Radar")
        except ImportError:
            logger.warning("desktop-notifier not installed. Desktop alerts disabled.")
            self.desktop_enabled = False
        except Exception as e:
            logger.warning(f"Desktop notifier init failed: {e}")
            self.desktop_enabled = False

    def _can_send(self) -> bool:
        """Check rate limit."""
        now = time.time()
        hour_ago = now - 3600
        recent = [t for t in self._sent_times if t > hour_ago]
        return len(recent) < self.max_per_hour

    async def send_setup_alert(self, setup) -> bool:
        """
        Send a desktop notification for a SETUP tier alert.
        Returns True if sent.
        """
        if not self.desktop_enabled or not self._notifier:
            return False
        if not self._can_send():
            logger.debug("Alert rate limit reached, skipping desktop notification")
            return False

        icon = "🟢" if setup.direction == "LONG" else "🔴"
        title = f"Vault Radar: {setup.symbol}"
        message = (
            f"{icon} {setup.strategy_tag}\n"
            f"Entry: {setup.format_entry()} | Stop: ${setup.stop_loss:.4g}\n"
            f"R:R: {setup.risk_reward}:1 | Conf: {setup.confidence}/100"
        )

        try:
            await self._notifier.send(title=title, message=message)
            self._sent_times.append(time.time())
            logger.info(f"Desktop alert sent: {setup.symbol}")
            return True
        except Exception as e:
            logger.warning(f"Desktop notification failed: {e}")
            return False

    async def send_regime_warning(self, regime_label: str, message: str) -> bool:
        """Send a regime change warning."""
        if not self.desktop_enabled or not self._notifier:
            return False
        try:
            await self._notifier.send(
                title=f"Vault Radar: Regime → {regime_label}",
                message=message,
            )
            self._sent_times.append(time.time())
            return True
        except Exception as e:
            logger.warning(f"Regime alert failed: {e}")
            return False
