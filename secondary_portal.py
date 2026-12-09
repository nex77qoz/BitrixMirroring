"""One additional Bitrix route served by the existing Telegram application."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import logging
import os
import re
from urllib.parse import urlsplit

from telegram.ext import Application

from bitrix_client import BitrixClient
from mirror_service import MirrorService
from mirror_state_store import MirrorStateStore
from settings import ChatMapping, Settings

logger = logging.getLogger("tg-bitrix-mirror")


def secondary_settings(primary: Settings) -> Settings | None:
    base = os.getenv("SECONDARY_BITRIX_WEBHOOK_BASE", "").strip().rstrip("/")
    if not base:
        return None
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.query or parsed.fragment):
        raise ValueError("SECONDARY_BITRIX_WEBHOOK_BASE must be a base HTTPS webhook URL")
    if parsed.hostname == urlsplit(primary.bitrix_webhook_base).hostname:
        raise ValueError("The secondary Bitrix portal must have a different hostname")

    bot_token = os.getenv("SECONDARY_BITRIX_BOT_TOKEN", "").strip()
    dialog_id = os.getenv("SECONDARY_BITRIX_DIALOG_ID", "").strip()
    if not bot_token or not re.fullmatch(r"chat[1-9][0-9]*", dialog_id):
        raise ValueError("Set SECONDARY_BITRIX_BOT_TOKEN and SECONDARY_BITRIX_DIALOG_ID (chat123)")
    try:
        bot_id = int(os.getenv("SECONDARY_BITRIX_BOT_ID", ""))
        telegram_chat_id = int(os.getenv("SECONDARY_TELEGRAM_CHAT_ID", ""))
    except ValueError:
        raise ValueError("Set numeric SECONDARY_BITRIX_BOT_ID and SECONDARY_TELEGRAM_CHAT_ID") from None
    if bot_id < 1 or telegram_chat_id >= 0:
        raise ValueError("The secondary route needs a positive Bitrix bot ID and a negative Telegram group ID")
    if not primary.mirror_internal_webhook_secret:
        raise ValueError("Set MIRROR_INTERNAL_WEBHOOK_SECRET for secondary portal diagnostics")

    # A changed destination starts with its own message links. Rotating a token
    # does not create a new database or lose the event offset.
    route = f"{parsed.hostname}:{bot_id}:{dialog_id}:{telegram_chat_id}"
    suffix = sha256(route.encode()).hexdigest()[:16]
    primary_db = Path(primary.mirror_state_db_path)
    db_path = primary_db.with_name(f"{primary_db.stem}.secondary-{suffix}.sqlite3")
    return replace(
        primary,
        bitrix_webhook_base=base,
        bitrix_bot_id=bot_id,
        bitrix_bot_token=bot_token,
        bitrix_bot_client_id="",
        bitrix_event_mode="fetch",
        bitrix_webhook_bridge_enabled=False,
        bitrix_reaction_policy="message_get",
        mirror_state_db_path=str(db_path),
        chat_mappings=(ChatMapping(1, telegram_chat_id, dialog_id, label=parsed.hostname),),
        file_cache_dir="",
    )


class SecondaryPortal:
    def __init__(self, settings: Settings, primary: MirrorService) -> None:
        self.mapping = settings.chat_mappings[0]
        self.client = BitrixClient(settings)
        self.mirror = MirrorService(
            settings, self.client, MirrorStateStore(settings.mirror_state_db_path),
            fixed_mapping=True, forwarding_gate=primary.is_forwarding_enabled,
        )
        self._startup: asyncio.Task | None = None
        self.ready = False
        self.error: str | None = None

    def start(self, application: Application) -> None:
        self._startup = asyncio.create_task(self._start_with_retry(application), name="secondary-bitrix-start")

    async def _start_with_retry(self, application: Application) -> None:
        while True:
            try:
                # The inbox stores pending message bodies. Restrict access before
                # SQLite creates the database and its sidecar files.
                fd = os.open(self.mirror.settings.mirror_state_db_path, os.O_CREAT | os.O_WRONLY, 0o600)
                os.close(fd)
                await self.mirror.start(application)
            except Exception as exc:
                self.error = getattr(exc, "code", type(exc).__name__)
                logger.warning("Secondary Bitrix startup failed: %s", self.error)
                await self.mirror.stop()
                await asyncio.sleep(30)
            else:
                self.ready = True
                self.error = None
                return

    async def stop(self) -> None:
        self.ready = False
        if self._startup is not None:
            self._startup.cancel()
            await asyncio.gather(self._startup, return_exceptions=True)
        try:
            await self.mirror.stop()
        finally:
            await self.client.close()

    async def status(self) -> dict:
        status = await self.mirror.event_status() if self.ready else {
            "mode": "fetch", "running": False, "last_error": self.error,
        }
        return {
            **status,
            "portal": self.mapping.label,
            "telegram_chat_id": self.mapping.tg_chat_id,
            "bitrix_dialog_id": self.mapping.bitrix_dialog_id,
        }
