from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bitrix_events import EventInbox, EventRuntime, EventContractError
from tests.helpers import make_settings


def event(event_id=1, *, dialog="chat42", message_id=10, kind="ONIMBOTV2MESSAGEADD", text="hello"):
    return {"eventId": event_id, "type": kind,
            "date": datetime.now(timezone.utc).isoformat(), "data": {
                "bot": {"id": 7, "type": "supervisor", "eventMode": "fetch"},
                "chat": {"id": int(dialog[4:]), "dialogId": dialog},
                "user": {"id": 11, "name": "Alice", "bot": False},
                "message": {"id": message_id, "chatId": int(dialog[4:]), "authorId": 11,
                            "text": text, "params": [], "isSystem": False}}}


def page(*events):
    return {"events": list(events), "nextOffset": events[-1]["eventId"] + 1 if events else 0, "hasMore": False}


class EventInboxTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "mirror.sqlite3")
        self.inbox = EventInbox(self.path, "https://example.org/rest/1/key", 7)
        self.inbox.acquire()
        self.addCleanup(self.inbox.release)
        await self.inbox.initialize()
        self.client = AsyncMock()
        self.handler = AsyncMock()
        self.runtime = EventRuntime(make_settings(bitrix_event_mode="fetch"), self.client, self.inbox, self.handler)

    async def test_offset_committed_before_next_request_and_restart(self):
        self.client.get_events.side_effect = [page(event()), {"events": [], "nextOffset": 2, "hasMore": False}]
        await self.runtime.fetch_once()
        self.assertEqual((await self.inbox.position())[0], 2)
        # No processing is required before acknowledging: inbox is the durable owner.
        self.assertEqual((await self.inbox.status())["states"], {"pending": 1})
        await self.runtime.fetch_once()
        self.assertEqual([c.kwargs["offset"] for c in self.client.get_events.await_args_list], [0, 2])
        other = EventInbox(self.path, "https://example.org/rest/9/rotated", 7)
        self.assertEqual(await other.position(), await self.inbox.position())

    async def test_invalid_whole_page_never_advances_or_persists_partial_batch(self):
        invalid = event(2)
        invalid["date"] = "invalid"
        with self.assertRaises(EventContractError):
            await self.inbox.persist_page(page(event(1), invalid), requested_offset=0)
        self.assertEqual((await self.inbox.position())[0], 0)
        self.assertEqual((await self.inbox.status())["queue_size"], 0)

    async def test_transaction_failure_rolls_back_events_and_offset(self):
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TRIGGER deny_offset BEFORE UPDATE OF next_offset ON bot_event_stream "
                       "BEGIN SELECT RAISE(ABORT, 'test storage failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.inbox.persist_page(page(event()), requested_offset=0)
        self.assertEqual((await self.inbox.position())[0], 0)
        self.assertEqual((await self.inbox.status())["queue_size"], 0)

    async def test_per_chat_order_and_other_chats_continue_during_retry(self):
        await self.inbox.persist_page(page(event(1), event(2), event(3, dialog="chat43")), requested_offset=0)
        first, other = await asyncio.gather(self.inbox.claim(), self.inbox.claim())
        self.assertEqual({first["event_id"], other["event_id"]}, {1, 3})
        self.assertIsNone(await self.inbox.claim())
        await self.inbox.failed(1, "NetworkError", 60)
        await self.inbox.set_state(3, "done")
        self.assertIsNone(await self.inbox.claim())
        await self.inbox.set_state(1, "done")
        self.assertEqual((await self.inbox.claim())["event_id"], 2)

    async def test_send_timeout_is_uncertain_and_blocks_chat(self):
        await self.inbox.persist_page(page(event(1), event(2)), requested_offset=0)
        async def failed_send(e):
            await self.inbox.mark_sending(e["event_id"])
            raise TimeoutError()
        self.runtime.handler = failed_send
        await self.runtime.process_once()
        self.assertEqual((await self.inbox.status())["states"], {"pending": 1, "uncertain": 1})
        self.assertFalse(await self.runtime.process_once())

    async def test_restart_retries_reads_but_quarantines_inflight_send(self):
        await self.inbox.persist_page(page(event(1), event(2, dialog="chat43")), requested_offset=0)
        await self.inbox.claim()
        await self.inbox.claim()
        await self.inbox.mark_sending(2)
        await self.inbox.initialize()
        self.assertEqual((await self.inbox.status())["states"], {"pending": 1, "uncertain": 1})

    async def test_completed_payload_is_scrubbed_and_id_retained(self):
        await self.inbox.persist_page(page(event(text="private content")), requested_offset=0)
        await self.runtime.process_once()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT data,state,event_id FROM bot_events").fetchone(), ("{}", "done", 1))
        self.assertIsNotNone((await self.inbox.status())["last_processed_at"])

    async def test_status_write_retries_without_repeating_delivery(self):
        await self.inbox.persist_page(page(event()), requested_offset=0)
        save = self.inbox.set_state

        async def fail_once(*args):
            if self.inbox.set_state.await_count == 1:
                raise sqlite3.OperationalError("database is locked")
            return await save(*args)

        with patch.object(self.inbox, "set_state", AsyncMock(side_effect=fail_once)), patch("bitrix_events.asyncio.sleep", AsyncMock()):
            await self.runtime.process_once()
        self.handler.assert_awaited_once()
        self.assertEqual((await self.inbox.status())["states"], {"done": 1})

    async def test_backpressure_does_not_fetch_when_full(self):
        self.runtime.settings = make_settings(bitrix_event_queue_limit=1)
        await self.inbox.persist_page(page(event()), requested_offset=0)
        self.assertFalse(await self.runtime.fetch_once())
        self.client.get_events.assert_not_awaited()
        self.assertEqual((await self.inbox.status())["last_error"], "LOCAL_QUEUE_FULL")

    async def test_duplicate_consumer_is_rejected(self):
        other = EventInbox(self.path, "https://example.org/rest/2/other-key", 7)
        with self.assertRaisesRegex(RuntimeError, "Another fetch consumer"):
            other.acquire()

    async def test_empty_page_cannot_skip_unseen_events(self):
        with self.assertRaises(EventContractError):
            await self.inbox.persist_page({"events": [], "nextOffset": 999, "hasMore": False}, requested_offset=0)

    async def test_wrong_bot_and_out_of_order_batches_are_rejected(self):
        wrong = event()
        wrong["data"]["bot"]["id"] = 8
        for batch in [page(wrong), page(event(2), event(1))]:
            with self.subTest(batch=batch), self.assertRaises(EventContractError):
                await self.inbox.persist_page(batch, requested_offset=0)
