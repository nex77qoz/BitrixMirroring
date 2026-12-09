"""Read-only registration/access checks. Does not consume or acknowledge events."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from types import SimpleNamespace
from urllib.parse import urlsplit

from dotenv import load_dotenv

from bitrix_client import BitrixClient
from settings import _parse_bool


def preflight_settings():
    base = os.getenv("BITRIX_WEBHOOK_BASE", "").strip().rstrip("/")
    token = os.getenv("BITRIX_BOT_TOKEN", "").strip()
    bot_id = int(os.getenv("BITRIX_BOT_ID", "0"))
    if bot_id < 1:
        raise ValueError("BITRIX_BOT_ID must be positive")
    mode = os.getenv("BITRIX_EVENT_MODE", "legacy").lower()
    if mode not in {"legacy", "fetch"}:
        raise ValueError("BITRIX_EVENT_MODE must be legacy or fetch")
    legacy_credentials = mode == "legacy" and not token and bool(os.getenv("BITRIX_BOT_CLIENT_ID", "").strip())
    if not token and not legacy_credentials:
        raise ValueError("BITRIX_BOT_TOKEN is required; CLIENT_ID is not a fetch bot token")
    parsed = urlsplit(base)
    allowed_schemes = ("https", "http") if legacy_credentials else ("https",)
    if parsed.scheme not in allowed_schemes or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("BITRIX_WEBHOOK_BASE must be a base HTTPS URL")
    proxy = os.getenv("SOCKS5_PROXY_URL", "").strip() if _parse_bool("ENABLE_SOCKS5_PROXY", "false") else None
    if proxy == "":
        raise ValueError("SOCKS5_PROXY_URL is required when the proxy is enabled")
    return SimpleNamespace(bitrix_webhook_base=base, bitrix_bot_token=token,
        bitrix_bot_id=bot_id, bitrix_event_mode=mode, request_timeout_seconds=20,
        socks5_proxy_url=proxy, bitrix_max_concurrent_requests=1, bitrix_retry_attempts=1,
        bitrix_retry_base_delay_seconds=1, bitrix_retry_max_delay_seconds=1)


async def check(args) -> dict:
    settings = preflight_settings()
    if not settings.bitrix_bot_token:
        if args.dialog_id is not None or args.message_id is not None:
            raise ValueError("These probes require BITRIX_BOT_TOKEN")
        return {"mode": "legacy", "registration_checked": False, "queue_consumed": False}
    client = BitrixClient(settings)
    try:
        result = {"bot": await client.validate_bot(), "queue_consumed": False}
        if args.dialog_id is not None:
            chat = (await client.get_bot_chat(args.dialog_id))["chat"]
            members = await client.get_bot_members(args.dialog_id)
            member_ids = [m.get("id") for m in members]
            parts = urlsplit(client.settings.bitrix_webhook_base).path.strip("/").split("/")
            owner_id = int(parts[1]) if len(parts) >= 3 and parts[0] == "rest" and parts[1].isdigit() else None
            complete = len(members) == chat.get("userCounter")
            result["chat_probe"] = {"dialog_id": chat.get("dialogId"), "type": chat.get("type"),
                "member_count": chat.get("userCounter"), "roster_complete": complete,
                "bot_is_member": client.settings.bitrix_bot_id in member_ids,
                "webhook_owner_absent": owner_id not in member_ids if complete and owner_id else None}
        if args.message_id is not None:
            message = await client.get_bot_message(args.message_id)
            context = await client.get_bot_message_context(args.message_id)
            snapshot = BitrixClient.snapshot_from_v2(message)
            item = snapshot.messages[0]
            result["access_probe"] = {"message_id": item.message_id,
                "chat_id": message["message"].get("chatId"), "file_count": len(item.file_ids),
                "reply_id": item.reply_id, "like_count": len(item.like_user_ids),
                "context_message_count": len(context["messages"])}
        return result
    finally:
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--message-id", type=int, help="Read a specific test message and context without printing text")
    parser.add_argument("--dialog-id", help="Check bot membership and absence of the webhook owner (up to 200 active members)")
    args = parser.parse_args()
    load_dotenv(args.env_file)
    try:
        print(json.dumps(asyncio.run(check(args)), ensure_ascii=False, indent=2))
    except Exception as exc:
        # Network exceptions may contain the complete incoming webhook URL.
        safe = str(exc) if isinstance(exc, ValueError) else getattr(exc, "code", type(exc).__name__)
        parser.exit(1, f"Bitrix preflight failed: {safe}\n")


if __name__ == "__main__":
    main()
