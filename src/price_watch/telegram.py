"""Telegram Bot sender via aiohttp (POST sendMessage, broadcast to multiple chats)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"


class TelegramSender:
    """Bounded Telegram requests; transport errors are reported without exposing tokens."""

    def __init__(self, bot_token: str, chat_ids: list[str]) -> None:
        self.bot_token = bot_token
        self.chat_ids = list(chat_ids)
        self._timeout = aiohttp.ClientTimeout(total=15)

    async def send(self, text: str) -> bool:
        """Broadcast ``text`` to all chat_ids; return True if every send was accepted."""
        if not self.chat_ids:
            return True
        try:
            async with aiohttp.ClientSession(timeout=self._timeout) as session:
                results = await asyncio.gather(
                    *[self._post(session, {"chat_id": cid, "text": text}) for cid in self.chat_ids]
                )
            return all(results)
        except Exception as exc:
            logger.error("telegram send failed (%s)", type(exc).__name__)
            return False

    async def send_to(self, chat_id: str, text: str) -> bool:
        """Send a single message to one chat (used for command replies)."""
        try:
            async with aiohttp.ClientSession(timeout=self._timeout) as session:
                return await self._post(session, {"chat_id": chat_id, "text": text})
        except Exception as exc:
            logger.error("telegram send_to failed (%s)", type(exc).__name__)
            return False

    async def fetch_updates(self, offset: int | None = None) -> list[dict]:
        """Poll getUpdates, returning new message entries (or [] on error)."""
        params = {"offset": offset} if offset is not None else {}
        url = f"{API_BASE}/bot{self.bot_token}/getUpdates"
        try:
            async with aiohttp.ClientSession(timeout=self._timeout) as session, session.get(url, params=params) as resp:
                if resp.status != 200:
                    logger.error("telegram getUpdates HTTP status %s", resp.status)
                    return []
                data = await resp.json()
            if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("result"), list):
                logger.error("telegram getUpdates returned an unsuccessful or malformed response")
                return []
            return [row for row in data["result"] if isinstance(row, dict)]
        except Exception as exc:
            logger.error("telegram getUpdates failed (%s)", type(exc).__name__)
            return []

    async def _post(self, session: aiohttp.ClientSession, payload: dict) -> bool:
        """POST the payload; split out so tests can pass a fake session."""
        url = f"{API_BASE}/bot{self.bot_token}/sendMessage"
        try:
            async with session.post(url, data=payload) as resp:
                if resp.status != 200:
                    logger.error("telegram sendMessage HTTP status %s", resp.status)
                    return False
                data = await resp.json()
                if not isinstance(data, dict) or data.get("ok") is not True:
                    logger.error("telegram sendMessage rejected the message")
                    return False
                return True
        except Exception as exc:
            logger.error("telegram sendMessage failed (%s)", type(exc).__name__)
            return False
