"""Notifications module for handling notification sending operations."""

import logging
from typing import Optional
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger(__name__)


def _redact_url(url: str) -> str:
    """Redact a URL to mask sensitive path information while showing domain.

    Args:
        url: The full URL to redact.

    Returns:
        A redacted URL showing only the domain (and scheme), with the path
        replaced by '***' if a path exists.
    """
    if not url:
        return url

    parsed = urlparse(url)

    if parsed.path and parsed.path != "/":
        redacted_path = "***"
    else:
        redacted_path = ""

    return f"{parsed.scheme}://{parsed.netloc}{redacted_path}"


class DiscordNotifier:
    """Discord notifier for sending webhooks to a Discord channel."""

    def __init__(self, webhook_url: str) -> None:
        """Initialize the DiscordNotifier with a webhook URL.

        Args:
            webhook_url: The Discord webhook URL to send notifications to.
        """
        self.webhook_url = webhook_url
        logger.info("DiscordNotifier initialized with webhook URL")

    async def send(self, message: str, username: Optional[str] = None) -> bool:
        """Send a message to the Discord webhook.

        Args:
            message: The message content to send.
            username: Optional custom username for the webhook.

        Returns:
            True if the message was sent successfully, False otherwise.
        """
        payload = {"content": message}
        if username:
            payload["username"] = username

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(self.webhook_url, json=payload) as response:
                    if response.status == 204:
                        logger.info("Message sent successfully to Discord")
                        return True
                    else:
                        logger.error(
                            f"Failed to send message to Discord: {response.status}"
                        )
                        return False
        except aiohttp.ClientError as e:
            logger.error(f"Error sending message to Discord: {e}")
            return False

    async def send_webhook(
        self, message: str, embeds: Optional[list] = None
    ) -> bool:
        """Send a message with optional embeds to the Discord webhook.

        Args:
            message: The message content to send.
            embeds: Optional list of embed dictionaries to send with the message.

        Returns:
            True if the webhook was sent successfully, False otherwise.
        """
        payload = {"content": message}
        if embeds:
            payload["embeds"] = embeds

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(self.webhook_url, json=payload) as response:
                    if response.status == 204:
                        logger.info("Webhook sent successfully to Discord")
                        return True
                    else:
                        logger.error(
                            f"Failed to send webhook to Discord: {response.status}"
                        )
                        return False
        except aiohttp.ClientError:
            logger.error("Failed to send Discord notification")
            return False
        except Exception:
            logger.error("Failed to send Discord notification")
            return False
