from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest, TimedOut, RetryAfter

from bitrix_events import EventContractError, EventInbox, EventRuntime
from mirror_service import MirrorService
from mirror_state_store import MirrorStateStore
from models import MirrorOrigin, BitrixFile
from tests.helpers import make_settings, make_message
from tests.test_bitrix_events import event, page


class FetchMirrorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = str(Path(self.temp.name) / "mirror.db")
        self.settings = make_settings(bitrix_event_mode="fetch", bitrix_reaction_policy="bot_only",
                                      mirror_state_db_path=path)
        self.store = MirrorStateStore(path)
        await self.store.initialize()
        await self.store.add_chat_mapping(-1001234567890, "chat42", [100], "test")
        self.bitrix = AsyncMock()
        self.service = MirrorService(self.settings, self.bitrix, self.store)
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(chat_id=-1001234567890, message_id=55,
                                                             date=datetime.now(timezone.utc))
        self.bot.send_document.return_value = self.bot.send_message.return_value
        self.service._application = SimpleNamespace(bot=self.bot)
        self.inbox = EventInbox(path, self.settings.bitrix_webhook_base, 7)
        self.inbox.acquire()
        self.addCleanup(self.inbox.release)
        await self.inbox.initialize()
        self.runtime = EventRuntime(self.settings, self.bitrix, self.inbox, self.service.handle_bitrix_event)
        self.service._event_runtime = self.runtime

    async def process(self, *events):
        offset, _ = await self.inbox.position()
        await self.inbox.persist_page(page(*events), requested_offset=offset)
        for _ in events:
            await self.runtime.process_once()

    async def link(self, message_id=9, *, origin=MirrorOrigin.BITRIX):
        await self.store.upsert_link(telegram_chat_id=-1001234567890, telegram_message_id=44,
            bitrix_message_id=message_id, origin=origin, telegram_message_date_unix=None,
            bitrix_author_id=11, last_seen_bitrix_revision="old", telegram_message_thread_id=100)

    async def test_v2_event_forwards_with_author_and_topic_without_history(self):
        self.service._last_seen_bitrix_message_ids["chat42"] = 99999
        await self.process(event())
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertIn("Alice", kwargs["text"])
        self.assertIn("hello", kwargs["text"])
        self.assertEqual(kwargs["message_thread_id"], 100)
        self.bitrix.get_recent_messages.assert_not_awaited()
        self.bitrix.get_messages_after.assert_not_awaited()
        self.bitrix.get_message_reply_id.assert_not_awaited()
        self.assertEqual((await self.store.get_link_by_bitrix_message(bitrix_message_id=10)).telegram_message_id, 55)

    async def test_same_message_in_second_event_is_not_resent(self):
        await self.process(event(1), event(2))
        self.bot.send_message.assert_awaited_once()
        self.assertEqual((await self.inbox.status())["states"], {"done": 2})

    async def test_reply_preserves_link_and_telegram_thread(self):
        await self.link(origin=MirrorOrigin.TELEGRAM)
        item = event()
        item["data"]["message"]["params"] = {"REPLY_ID": "9"}
        await self.process(item)
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_to_message_id"], 44)
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 100)

    async def test_edit_updates_existing_message_and_keeps_link(self):
        await self.link(10)
        await self.process(event(kind="ONIMBOTV2MESSAGEUPDATE", text="changed"))
        self.bot.edit_message_text.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual((await self.store.get_link_by_bitrix_message(bitrix_message_id=10)).telegram_message_id, 44)

    async def test_edit_and_reaction_do_not_reach_a_previous_topic(self):
        await self.link(10)
        mapping = (await self.store.load_all_chat_mappings())[0]
        await self.store.update_chat_mapping_topic_ids(mapping.mapping_id, [101])
        reaction = event(2, kind="ONIMBOTV2REACTIONCHANGE")
        reaction["data"]["reaction"] = "like"
        await self.process(event(1, kind="ONIMBOTV2MESSAGEUPDATE"), reaction)
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.set_message_reaction.assert_not_awaited()
        self.assertEqual((await self.inbox.status())["states"], {"done": 2})

    async def test_missing_telegram_copy_keeps_queue_moving(self):
        await self.link(10)
        self.bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
        await self.process(event(1, kind="ONIMBOTV2MESSAGEUPDATE"), event(2, message_id=11))
        self.bot.send_message.assert_awaited_once()
        self.assertEqual((await self.inbox.status())["states"], {"done": 2})

    async def test_oversize_attachment_sends_text_and_keeps_queue_moving(self):
        item = event()
        item["data"]["message"]["params"] = {"FILE_ID": ["123"]}
        self.bitrix.download_bot_attachment.side_effect = EventContractError("ATTACHMENT_TOO_LARGE")
        await self.process(item, event(2, message_id=11))
        self.assertIn("Файл слишком большой", self.bot.send_message.await_args_list[0].kwargs["text"])
        self.assertEqual((await self.inbox.status())["states"], {"done": 2})

    async def test_file_id_is_downloaded_by_bot_and_forwarded(self):
        item = event()
        item["data"]["message"]["params"] = {"FILE_ID": ["123"]}
        self.bitrix.download_bot_attachment.return_value = (b"file bytes", BitrixFile(123, "test.txt", None, "text/plain", "file", False))
        await self.process(item)
        self.bitrix.download_bot_attachment.assert_awaited_once_with(123)
        self.assertEqual(self.bot.send_document.await_args.kwargs["document"].getvalue(), b"file bytes")

    async def test_timed_out_send_is_not_blindly_repeated(self):
        self.bot.send_message.side_effect = TimedOut()
        await self.process(event(1), event(2, message_id=11))
        self.bot.send_message.assert_awaited_once()
        self.assertEqual((await self.inbox.status())["states"], {"pending": 1, "uncertain": 1})

    async def test_rate_limit_is_retried_without_ambiguous_delivery(self):
        self.bot.send_message.side_effect = RetryAfter(1)
        await self.process(event())
        self.assertEqual((await self.inbox.status())["states"], {"retry": 1})

    async def test_own_messages_and_old_history_are_ignored(self):
        own = event(1)
        own["data"]["message"]["authorId"] = 7
        old = event(2)
        old["date"] = "2000-01-01T00:00:00+00:00"
        await self.process(own, old)
        self.bot.send_message.assert_not_awaited()

    async def test_connect_command_works_without_mapping(self):
        await self.process(event(dialog="chat43", text="/tg_connect"))
        self.bitrix.send_message.assert_awaited_once()
        self.assertIn("/connect chat43 ", self.bitrix.send_message.await_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_bot_reaction_uses_current_aggregate_and_ignores_own_like(self):
        await self.link(10, origin=MirrorOrigin.TELEGRAM)
        item = event(kind="ONIMBOTV2REACTIONCHANGE")
        item["data"].update(reaction="like", action="delete")
        item["data"]["message"]["authorId"] = 7
        message = dict(item["data"]["message"], params={"LIKE": [7, 12]})
        self.bitrix.get_bot_message.return_value = {"message": message, "user": {"id": 7}}
        await self.process(item)
        self.assertEqual(len(self.bot.set_message_reaction.await_args.kwargs["reaction"]), 1)

    async def test_pause_consumes_events_without_delivering(self):
        self.service._forwarding_enabled = False
        await self.process(event())
        self.bot.send_message.assert_not_awaited()
        self.assertEqual((await self.inbox.status())["states"], {"done": 1})

    async def test_legacy_event_is_blocked_instead_of_silently_ignored(self):
        await self.process(event(kind="ONIMBOTMESSAGEADD"))
        self.assertEqual((await self.inbox.status())["states"], {"blocked": 1})

    async def test_employee_reactions_reconcile_by_bot_message_id_without_history(self):
        await self.link(10)
        payload = event()["data"]["message"]
        payload["params"] = {"LIKE": ["12"]}
        self.bitrix.get_bot_message.return_value = {"message": payload, "user": {"id": 11}}
        await self.service.reconcile_reactions_once(spacing=0)
        self.bot.set_message_reaction.assert_awaited_once()
        self.assertEqual(len(self.bot.set_message_reaction.await_args.kwargs["reaction"]), 1)
        self.bitrix.get_recent_messages.assert_not_awaited()
        link = await self.store.get_link_by_bitrix_message(bitrix_message_id=10)
        self.assertEqual(link.last_seen_bitrix_likes, "12")

        # Removing the employee's like must remove only the bot's Telegram reaction.
        self.bitrix.get_bot_message.return_value = {"message": {**payload, "params": []}, "user": {"id": 11}}
        await self.service.reconcile_reactions_once(spacing=0)
        self.assertEqual(self.bot.set_message_reaction.await_args.kwargs["reaction"], [])

    async def test_employee_reaction_resolves_numeric_direct_dialog(self):
        tg_chat = -1001234567890
        await self.store.add_chat_mapping(tg_chat, "129", [101], "private")
        await self.store.upsert_link(
            telegram_chat_id=tg_chat, telegram_message_id=44, bitrix_message_id=10,
            origin=MirrorOrigin.BITRIX, telegram_message_date_unix=None, bitrix_author_id=129,
            last_seen_bitrix_revision="old", telegram_message_thread_id=101,
        )
        self.bitrix.get_bot_message.return_value = {"message": {
            "id": 10, "chatId": 112, "authorId": 129, "text": "test", "params": {"LIKE": ["12"]},
        }}
        self.bitrix.get_bot_chat.return_value = {"chat": {"id": 112, "dialogId": "129"}}
        await self.service.reconcile_reactions_once(spacing=0)
        self.bitrix.get_bot_chat.assert_awaited_once_with("129")
        self.bot.set_message_reaction.assert_awaited_once()

    async def test_bot_own_like_does_not_create_reaction_echo(self):
        await self.link(10)
        payload = event()["data"]["message"]
        payload["params"] = {"LIKE": ["7"]}
        self.bitrix.get_bot_message.return_value = {"message": payload, "user": {"id": 11}}
        await self.service.reconcile_reactions_once(spacing=0)
        self.assertEqual(self.bot.set_message_reaction.await_args.kwargs["reaction"], [])

    async def test_existing_links_survive_event_queue_restart(self):
        await self.link(10)
        await self.inbox.persist_page(page(event()), requested_offset=0)
        await self.inbox.claim()
        await self.inbox.mark_sending(1)
        await self.inbox.initialize()
        self.assertEqual((await self.inbox.status())["states"], {"done": 1})
        self.assertEqual((await self.store.get_link_by_bitrix_message(bitrix_message_id=10)).telegram_message_id, 44)

    async def test_plain_group_reply_thread_is_not_a_forum_header(self):
        await self.link(9)
        self.bitrix.send_message.return_value = 20
        message = make_message(message_id=66, message_thread_id=44,
            chat=SimpleNamespace(id=-1001234567890, type="supergroup", title="Test", is_forum=False),
            reply_to_message=SimpleNamespace(message_id=44))
        try:
            await self.service.enqueue_telegram_message(message)
            await asyncio.wait_for(self.service._channel_queues[message.chat_id].join(), timeout=2)
            self.assertEqual(self.bitrix.send_message.await_args.kwargs["reply_id"], 9)
            stored = await self.store.get_link_by_bitrix_message(bitrix_message_id=20)
            self.assertIsNone(stored.telegram_message_thread_id)
        finally:
            await self.service.stop()
