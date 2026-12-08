import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

ATTEMPTS = 6


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, http: httpx.AsyncClient, token: str, chat_id: str) -> None:
        self._http = http
        self._url = f"https://api.telegram.org/bot{token}"
        self._chat_id = chat_id

    async def send(self, text: str) -> int:
        result = await self._call("sendMessage", {"text": text})
        return int(result["message_id"])

    async def edit(self, message_id: int, text: str) -> None:
        await self._call("editMessageText", {"message_id": message_id, "text": text})

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {"chat_id": self._chat_id, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}, **payload}
        for attempt in range(ATTEMPTS):
            delay = 2.0**attempt
            try:
                resp = await self._http.post(f"{self._url}/{method}", json=body)
                data = resp.json()
            except (httpx.TransportError, ValueError) as exc:
                log.warning("telegram %s failed (attempt %d): %s", method, attempt + 1, exc)
            else:
                if data.get("ok"):
                    return data["result"] if isinstance(data["result"], dict) else {}
                description = data.get("description", "")
                if "message is not modified" in description:
                    return {}
                if resp.status_code == 429:
                    delay = float(data.get("parameters", {}).get("retry_after", delay))
                elif resp.status_code < 500:
                    raise TelegramError(f"{method}: {resp.status_code} {description}")
                log.warning("telegram %s: %s %s (attempt %d)", method, resp.status_code, description, attempt + 1)
            if attempt + 1 < ATTEMPTS:
                await asyncio.sleep(delay)
        raise TelegramError(f"{method}: gave up after {ATTEMPTS} attempts")
