import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bitrix_events import EventInbox, EventRuntime
from handlers import on_edited_message, on_message, on_message_reaction
from mirror_service import MirrorService
from mirror_state_store import MirrorStateStore
from secondary_portal import secondary_settings
from tests.helpers import make_mapping, make_message, make_settings
from tests.test_bitrix_events import event, page


class TwoPortalsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        primary_chat = make_mapping(tg_chat_id=-100111)
        obsolete_chat = make_mapping(mapping_id=2, tg_chat_id=-100222, bitrix_dialog_id="chat99")
        self.primary_settings = make_settings(
            bitrix_event_mode="fetch", chat_mappings=(primary_chat, obsolete_chat),
            mirror_state_db_path=str(Path(self.directory.name) / "mirror.sqlite3"),
        )
        with patch.dict("os.environ", {
            "SECONDARY_BITRIX_WEBHOOK_BASE": "https://old.example.org/rest/1/test",
            "SECONDARY_BITRIX_BOT_TOKEN": "old-test-token",
            "SECONDARY_BITRIX_BOT_ID": "7",
            "SECONDARY_BITRIX_DIALOG_ID": "chat42",
            "SECONDARY_TELEGRAM_CHAT_ID": "-100222",
        }):
            self.secondary_settings = secondary_settings(self.primary_settings)

        primary_store = MirrorStateStore(self.primary_settings.mirror_state_db_path)
        self.primary = MirrorService(self.primary_settings, AsyncMock(), primary_store,
                                     excluded_telegram_chat_id=-100222)
        other = self.secondary_settings
        secondary_store = MirrorStateStore(other.mirror_state_db_path)
        self.secondary = MirrorService(other, AsyncMock(), secondary_store, fixed_mapping=True,
                                       forwarding_gate=self.primary.is_forwarding_enabled)
        for mirror in (self.primary, self.secondary):
            await mirror.state_store.initialize()
            self.addAsyncCleanup(mirror.stop)
        for mapping in self.primary_settings.chat_mappings:
            await primary_store.add_chat_mapping(mapping.tg_chat_id, mapping.bitrix_dialog_id, [], "")

        self.route = SimpleNamespace(mapping=other.chat_mappings[0], ready=True, mirror=self.secondary)
        self.context = SimpleNamespace(application=SimpleNamespace(
            bot_data={"mirror_service": self.primary, "secondary_portal": self.route}))

    async def test_each_group_sends_edits_and_reacts_on_its_own_portal(self):
        for mirror, group in [(self.primary, -100111), (self.secondary, -100222)]:
            mirror.bitrix.send_message.return_value = 10  # Same Bitrix ID on both portals.
            message = make_message(chat_id=group, text=f"message in {group}")
            await on_message(SimpleNamespace(effective_message=message), self.context)
            await asyncio.wait_for(mirror._channel_queues[group].join(), timeout=2)
            await on_edited_message(SimpleNamespace(effective_message=message), self.context)
            reaction = SimpleNamespace(chat=message.chat, user=None, message_id=message.message_id,
                                       new_reaction=[object()])
            reaction.chat.id = group
            await on_message_reaction(SimpleNamespace(message_reaction=reaction), self.context)
        for mirror, group in [(self.primary, -100111), (self.secondary, -100222)]:
            mirror.bitrix.send_message.assert_awaited_once()
            self.assertIn(str(group), mirror.bitrix.send_message.await_args.args[0])
            mirror.bitrix.update_message.assert_awaited_once()
            mirror.bitrix.set_message_like.assert_awaited_once_with(10, liked=True)
            link = await mirror.state_store.get_link_by_bitrix_message(bitrix_message_id=10)
            self.assertEqual(link.telegram_chat_id, group)

    async def test_same_event_dialog_and_message_ids_are_delivered_to_different_groups(self):
        for mirror, group in [(self.primary, -100111), (self.secondary, -100222)]:
            settings = mirror.settings
            bot = AsyncMock()
            bot.send_message.return_value = SimpleNamespace(chat_id=group, message_id=8, date=None)
            mirror._application = SimpleNamespace(bot=bot)
            inbox = EventInbox(settings.mirror_state_db_path, settings.bitrix_webhook_base, 7)
            await inbox.initialize()
            runtime = EventRuntime(settings, mirror.bitrix, inbox, mirror.handle_bitrix_event)
            mirror._event_runtime = runtime
            await inbox.persist_page(page(event()), requested_offset=0)
            await runtime.process_once()
            self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], group)
            self.assertEqual((await inbox.status())["states"], {"done": 1})
            self.assertEqual((await mirror.state_store.get_link_by_bitrix_message(bitrix_message_id=10)).telegram_chat_id, group)

    async def test_reserved_chat_never_falls_back_to_primary_during_outage(self):
        self.route.ready = False
        await self.primary.reload_mappings()
        self.assertIsNone(self.primary.get_mapping_for_bitrix_dialog("chat99"))
        message = make_message(chat_id=-100222)
        await on_message(SimpleNamespace(effective_message=message), self.context)
        self.primary.bitrix.send_message.assert_not_awaited()
        self.secondary.bitrix.send_message.assert_not_awaited()

    async def test_secondary_inbox_ignores_other_dialogs(self):
        settings = self.secondary.settings
        bot = AsyncMock()
        self.secondary._application = SimpleNamespace(bot=bot)
        inbox = EventInbox(settings.mirror_state_db_path, settings.bitrix_webhook_base, 7,
                           dialog_id="chat42")
        await inbox.initialize()
        runtime = EventRuntime(settings, self.secondary.bitrix, inbox, self.secondary.handle_bitrix_event)
        self.secondary._event_runtime = runtime
        await inbox.persist_page(page(event(dialog="chat99", text="outside configured chat")), requested_offset=0)
        self.assertFalse(await runtime.process_once())
        bot.send_message.assert_not_awaited()
        self.assertEqual((await inbox.status())["states"], {})
        self.assertEqual((await inbox.position())[0], 2)

    async def test_global_pause_also_stops_secondary_outgoing_messages(self):
        await self.primary.set_forwarding_enabled(False)
        message = make_message(chat_id=-100222)
        await on_message(SimpleNamespace(effective_message=message), self.context)
        self.secondary.bitrix.send_message.assert_not_awaited()
        self.assertEqual(self.secondary._channel_queues, {})
