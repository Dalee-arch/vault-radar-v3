"""
Notion Trading Journal integration.
Creates a journal entry when user presses 'n' on a setup.
Falls back to clipboard if no Notion token.
"""

import json
import logging
from datetime import date
from typing import Optional

import requests

logger = logging.getLogger(__name__)

NOTION_API_URL = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"


def _confidence_to_quality(confidence: int) -> str:
    if confidence >= 75:
        return "A+ Planned"
    if confidence >= 60:
        return "B Decent"
    return "C Questionable"


def _format_notion_content(setup) -> str:
    """Build the text content block for the Notion page."""
    targets_str = (
        f"T1 {_fmt(setup.targets[0])} | "
        f"T2 {_fmt(setup.targets[1]) if len(setup.targets) > 1 else '—'} | "
        f"T3 {_fmt(setup.targets[2]) if len(setup.targets) > 2 else '—'}"
        if setup.targets
        else "N/A"
    )

    entry_str = (
        f"${setup.entry_zone[0]:.4g}-${setup.entry_zone[1]:.4g}"
        if len(setup.entry_zone) == 2
        else f"${setup.entry_zone[0]:.4g}"
    )

    breakdown_str = setup.breakdown.summary() if setup.breakdown else ""

    evidence_lines = "\n".join(f"• {e}" for e in setup.evidence)

    content = f"""Strategy: {setup.strategy_tag}
Structure: {setup.structure}

Entry: {entry_str}
Stop: ${setup.stop_loss:.4g}
Targets: {targets_str}
R:R: {setup.risk_reward}:1

Evidence:
{evidence_lines}

Why now: {setup.why_now}
Invalidation: {setup.invalidation}

Confidence: {setup.confidence}/100
{breakdown_str}
"""
    return content


def _fmt(price: float) -> str:
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:.4f}"
    return f"${price:.6f}"


class NotionClient:
    """Creates Notion database entries for trade setups."""

    def __init__(self, token: str, db_id: str):
        self.token = token
        self.db_id = db_id
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        }

    def create_trade_entry(self, setup) -> Optional[str]:
        """
        Create a new page in the Trading Journal database.
        Returns the page URL if successful, None otherwise.
        """
        entry_midpoint = (
            (setup.entry_zone[0] + setup.entry_zone[1]) / 2
            if len(setup.entry_zone) == 2
            else setup.entry_zone[0]
        )

        content = _format_notion_content(setup)

        # Build rich text content blocks
        text_blocks = []
        for line in content.split("\n"):
            text_blocks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": line or " "}}]
                },
            })

        payload = {
            "parent": {"database_id": self.db_id},
            "properties": {
                "Pair": {
                    "title": [
                        {"type": "text", "text": {"content": setup.symbol.replace("USDT", "/USDT")}}
                    ]
                },
                "Entry Price": {"number": entry_midpoint},
                "Status": {"select": {"name": "Open"}},
                "Trade Type": {"select": {"name": "Planned Setup"}},
            },
            "children": text_blocks[:100],  # Notion limit
        }

        # Optional properties — add if they exist in the DB schema
        setup_quality = _confidence_to_quality(setup.confidence)
        try:
            payload["properties"]["Setup Quality"] = {"select": {"name": setup_quality}}
        except Exception:
            pass

        try:
            resp = requests.post(
                f"{NOTION_API_URL}/pages",
                headers=self.headers,
                json=payload,
                timeout=10,
            )
            resp.raise_for_status()
            page = resp.json()
            page_url = page.get("url", "")
            logger.info(f"Notion entry created: {page_url}")
            return page_url
        except requests.exceptions.RequestException as e:
            logger.error(f"Notion API error: {e}")
            return None


def copy_to_clipboard(setup) -> bool:
    """Fallback: copy setup summary to clipboard."""
    content = _format_notion_content(setup)
    try:
        import subprocess
        # Try xclip, xsel, or pbcopy
        for cmd in [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["pbcopy"]]:
            try:
                proc = subprocess.run(cmd, input=content.encode(), timeout=3)
                if proc.returncode == 0:
                    logger.info("Setup copied to clipboard")
                    return True
            except FileNotFoundError:
                continue
    except Exception as e:
        logger.warning(f"Clipboard copy failed: {e}")
    return False


def send_to_notion_or_clipboard(setup, config: dict) -> str:
    """
    Send setup to Notion if configured, otherwise copy to clipboard.
    Returns a status message.
    """
    notion_cfg = config.get("notion", {})
    if notion_cfg.get("enabled") and notion_cfg.get("token"):
        client = NotionClient(
            token=notion_cfg["token"],
            db_id=notion_cfg["trading_journal_db"],
        )
        url = client.create_trade_entry(setup)
        if url:
            return f"✅ Added to Notion: {url}"
        return "❌ Notion failed — check token and database ID"
    else:
        ok = copy_to_clipboard(setup)
        if ok:
            return "📋 Copied to clipboard (Notion not configured)"
        return "ℹ️ Notion not configured. Set notion.enabled=true in config.yaml"
