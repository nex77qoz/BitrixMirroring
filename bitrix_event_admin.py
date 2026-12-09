"""Inspect/reconcile the durable inbox with the main service STOPPED."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3

from dotenv import load_dotenv

from bitrix_events import EventInbox
from bitrix_client import BitrixClient
from mirror_service import MirrorService
from mirror_state_store import MirrorStateStore
from models import MirrorOrigin


async def run(args):
    inbox = EventInbox(os.getenv("MIRROR_STATE_DB_PATH", "mirror_state.sqlite3"),
                       os.environ["BITRIX_WEBHOOK_BASE"], int(os.environ["BITRIX_BOT_ID"]))
    inbox.acquire()
    try:
        if not inbox.path.exists():
            raise ValueError("Event database does not exist")
        # Do not initialize/recover merely to inspect state.
        if args.action == "status":
            print(json.dumps(await inbox.status(), ensure_ascii=False, indent=2))
            return
        if not args.confirm_reconciled or args.event_id is None:
            raise ValueError("Mutation requires --event-id and --confirm-reconciled after checking remote delivery")
        with sqlite3.connect(inbox.path) as db:
            row = db.execute("SELECT state,type,dialog_id,data FROM bot_events WHERE scope=? AND event_id=?",
                             (inbox.scope, args.event_id)).fetchone()
        if row is None or row[0] not in {"uncertain", "blocked", "retry"}:
            raise ValueError("Select an uncertain, blocked or retry event")
        if args.action == "link":
            if row[1] != "ONIMBOTV2MESSAGEADD" or not args.telegram_message_id or args.telegram_message_id < 1:
                raise ValueError("Link requires a MESSAGEADD event and --telegram-message-id verified in Telegram")
            with sqlite3.connect(inbox.path) as db:
                mapping = db.execute("SELECT tg_chat_id,topic_ids FROM chat_mappings WHERE bitrix_dialog_id=?",
                                     (row[2],)).fetchone()
            if mapping is None:
                raise ValueError("No current mapping for event dialog")
            snapshot = BitrixClient.snapshot_from_v2(json.loads(row[3]))
            message = snapshot.messages[0]
            store = MirrorStateStore(str(inbox.path))
            existing = await store.get_link_by_bitrix_message(bitrix_message_id=message.message_id)
            if existing and (existing.telegram_message_id != args.telegram_message_id or existing.telegram_chat_id != mapping[0]):
                raise ValueError("A different message link already exists")
            by_telegram = await store.get_link_by_telegram_message(
                telegram_chat_id=mapping[0], telegram_message_id=args.telegram_message_id,
            )
            if by_telegram and by_telegram.bitrix_message_id != message.message_id:
                raise ValueError("This Telegram message already links to a different Bitrix message")
            await store.upsert_link(telegram_chat_id=mapping[0], telegram_message_id=args.telegram_message_id,
                bitrix_message_id=message.message_id, origin=MirrorOrigin.BITRIX, telegram_message_date_unix=None,
                bitrix_author_id=message.author_id,
                last_seen_bitrix_revision=MirrorService._build_bitrix_revision(message),
                telegram_message_thread_id=args.telegram_thread_id)
        # 'complete' is an explicit skip. 'link' records a verified successful delivery.
        await inbox.set_state(args.event_id, "pending" if args.action == "retry" else "done")
        print(json.dumps({"event_id": args.event_id, "action": args.action}))
    finally:
        inbox.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "retry", "complete", "link"])
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--event-id", type=int)
    parser.add_argument("--confirm-reconciled", action="store_true")
    parser.add_argument("--telegram-message-id", type=int)
    parser.add_argument("--telegram-thread-id", type=int)
    args = parser.parse_args()
    load_dotenv(args.env_file)
    try:
        asyncio.run(run(args))
    except Exception as exc:
        safe = str(exc) if isinstance(exc, (ValueError, RuntimeError, KeyError)) else type(exc).__name__
        parser.exit(1, f"Event administration failed: {safe}\n")


if __name__ == "__main__":
    main()
