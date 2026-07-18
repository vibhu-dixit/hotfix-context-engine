"""
notifier/dispatcher.py
──────────────────────
Chat notification dispatcher.

Sends enriched hot-fix context briefs to Slack and/or Discord channels via
their respective incoming webhook URLs.  Both destinations are optional —
the dispatcher silently skips any channel whose webhook URL is not
configured.

Slack  → https://api.slack.com/messaging/webhooks
Discord → https://discord.com/developers/docs/resources/webhook
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

logger = logging.getLogger(__name__)

_TIMEOUT = 10  # seconds

_retry = retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException)),
)


# ─────────────────────────────────────────────────────────────────────────────
#  Data class for the context brief
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ContextBrief:
    """
    Everything needed to compose a notification message.

    Attributes
    ----------
    error_summary:
        Short crash description (type + message + location).
    root_cause:
        Gemini-deduced root-cause sentence(s).
    sentry_url:
        Permalink to the Sentry issue (optional).
    environment:
        Deployment environment label (e.g. ``"production"``).
    release:
        Application release/version string (optional).
    """
    error_summary: str
    root_cause: str
    sentry_url: str | None = None
    environment: str | None = None
    release: str | None = None


# ─────────────────────────────────────────────────────────────────────────────
#  Message formatters
# ─────────────────────────────────────────────────────────────────────────────

def _slack_payload(brief: ContextBrief) -> dict[str, Any]:
    """
    Build a Slack Block Kit message payload.

    Produces a rich card with colour-coded severity, the crash summary,
    and the AI-generated root-cause deduction.
    """
    env_label = f"*Environment:* {brief.environment}" if brief.environment else ""
    release_label = f"*Release:* {brief.release}" if brief.release else ""
    meta_parts = [p for p in [env_label, release_label] if p]
    meta_text = "   |   ".join(meta_parts) if meta_parts else "_metadata unavailable_"

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "🔥 Hot Fix Context Engine — Root Cause Brief",
                "emoji": True,
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Crash Summary*\n```{brief.error_summary}```",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*🤖 AI Root-Cause Deduction*\n{brief.root_cause}",
            },
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": meta_text},
            ],
        },
    ]

    if brief.sentry_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View in Sentry →", "emoji": True},
                        "url": brief.sentry_url,
                        "style": "danger",
                    }
                ],
            }
        )

    return {"blocks": blocks}


def _discord_payload(brief: ContextBrief) -> dict[str, Any]:
    """
    Build a Discord webhook embed payload.
    """
    fields: list[dict[str, Any]] = []

    if brief.environment:
        fields.append({"name": "Environment", "value": brief.environment, "inline": True})
    if brief.release:
        fields.append({"name": "Release", "value": brief.release, "inline": True})
    if brief.sentry_url:
        fields.append({"name": "Sentry Link", "value": f"[View Issue]({brief.sentry_url})", "inline": False})

    embed: dict[str, Any] = {
        "title": "🔥 Hot Fix Context Engine — Root Cause Brief",
        "color": 0xFF4444,  # red
        "fields": [
            {
                "name": "💥 Crash Summary",
                "value": f"```{brief.error_summary[:1000]}```",
                "inline": False,
            },
            {
                "name": "🤖 AI Root-Cause Deduction",
                "value": brief.root_cause[:1024],
                "inline": False,
            },
            *fields,
        ],
        "footer": {"text": "Powered by Supermemory + Gemini 2.5 Flash"},
    }

    return {"embeds": [embed]}


# ─────────────────────────────────────────────────────────────────────────────
#  HTTP senders
# ─────────────────────────────────────────────────────────────────────────────

@_retry
async def _post_webhook(url: str, payload: dict[str, Any], label: str) -> None:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        logger.info("Notification sent to %s (HTTP %d)", label, response.status_code)


# ─────────────────────────────────────────────────────────────────────────────
#  Public interface
# ─────────────────────────────────────────────────────────────────────────────

async def dispatch(brief: ContextBrief) -> dict[str, bool]:
    """
    Send the context brief to all configured notification channels.

    Returns a dict mapping channel name → success boolean.
    """
    results: dict[str, bool] = {}

    slack_url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    if not slack_url and not discord_url:
        logger.warning(
            "No notification webhook URLs configured. "
            "Set SLACK_WEBHOOK_URL and/or DISCORD_WEBHOOK_URL in .env"
        )
        return results

    if slack_url:
        try:
            await _post_webhook(slack_url, _slack_payload(brief), "Slack")
            results["slack"] = True
        except Exception as exc:  # noqa: BLE001
            logger.error("Slack notification failed: %s", exc)
            results["slack"] = False

    if discord_url:
        try:
            await _post_webhook(discord_url, _discord_payload(brief), "Discord")
            results["discord"] = True
        except Exception as exc:  # noqa: BLE001
            logger.error("Discord notification failed: %s", exc)
            results["discord"] = False

    return results
