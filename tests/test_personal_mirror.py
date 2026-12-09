from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram import Chat, Document, Message, User
from telegram.error import BadRequest, RetryAfter, TimedOut

from personal_mirror import PersonalMirror, PersonalMirrorError


def event(event_id, *, message_id=100, dialog="24", author=24, text="Привет", date=120, update=False, files=()):
    chat_id = int(dialog[4:]) if dialog.startswith("chat") else 9
    date = datetime.fromtimestamp(date, timezone.utc).isoformat()
    return {
        "id": event_id, "type": "ONIMV2MESSAGEUPDATE" if update else "ONIMV2MESSAGEADD", "date": date,
        "data": {
            "chat": {
                "id": chat_id, "dialogId": dialog, "type": "chat" if dialog.startswith("chat") else "private",
                "name": "Проект" if dialog.startswith("chat") else "",
            },
            "message": {
                "id": message_id, "chatId": chat_id, "authorId": author, "text": text, "date": date,
                "params": {"FILE_ID": [str(file_id) for file_id in files]} if files else [],
            },
            "user": {"id": author, "name": f"Сотрудник {author}"},
        },
    }


def telegram_message(chat_id, thread, message_id, *, quoted=None, text="Ответ", caption=None, edit_at=None,
                     document=None, user_id=None):
    chat = Chat(chat_id, "private")
    return Message(
        message_id, datetime.fromtimestamp(150, timezone.utc), chat,
        from_user=User(user_id or chat_id, "Сотрудник", False), text=text, caption=caption,
        message_thread_id=thread, is_topic_message=True, document=document, reply_to_message=quoted,
        edit_date=datetime.fromtimestamp(edit_at, timezone.utc) if edit_at else None,
    )


class PersonalMirrorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "personal.sqlite3"
        self.auth = SimpleNamespace(
            portal_url="https://portal.example",
            get_access_token=AsyncMock(side_effect=lambda link: f"access-{link.id}"),
        )
        self.link = SimpleNamespace(id=1, telegram_user_id=7001, bitrix_user_id=52, enabled_at=101.7)
        self.other = SimpleNamespace(id=2, telegram_user_id=7002, bitrix_user_id=53, enabled_at=102.1)
        self.bot = AsyncMock()
        self.bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=10)
        self.bot.send_message.return_value = SimpleNamespace(message_id=15)
        self.bot.send_photo.return_value = SimpleNamespace(message_id=16)
        self.bot.send_document.return_value = SimpleNamespace(message_id=17)
        self.requests = []
        self.response = None
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.request))
        self.addAsyncCleanup(self.http.aclose)
        self.mirror = await self.open_mirror()

    async def open_mirror(self):
        mirror = PersonalMirror(self.path, self.auth, self.bot, http=self.http)
        await mirror.initialize()
        return mirror

    def request(self, request):
        payload = json.loads(request.content) if request.method == "POST" else {}
        method = request.url.path.removeprefix("/rest/")
        self.requests.append((method, payload))
        if self.response is not None:
            response = self.response(request, method, payload)
            if response is not None:
                return response
        if method == "im.recent.list":
            return httpx.Response(200, json={"result": {
                "items": [{"id": "chat99", "chat_id": 99, "type": "chat", "title": "Проект"}], "hasMore": False,
            }})
        if method == "im.message.add":
            return httpx.Response(200, json={"result": 200})
        if method == "im.v2.File.upload":
            return httpx.Response(200, json={"result": {"messageId": 201}})
        if method == "im.message.update":
            return httpx.Response(200, json={"result": True})
        if method == "im.v2.File.download":
            file_id = payload["fileId"]
            return httpx.Response(200, json={"result": {
                "downloadUrl": f"https://portal.example/rest/download.json?token=file-{file_id}",
            }})
        if method == "download.json":
            image = request.url.params["token"] == "file-23"
            return httpx.Response(200, content=b"test bytes", headers={
                "Content-Type": "image/png" if image else "application/pdf",
                "Content-Disposition": 'attachment; filename="image.png"' if image else 'attachment; filename="report.pdf"',
            })
        raise AssertionError(f"Unexpected method {method}")

    async def test_group_scope_activation_duplicates_and_disabled_delivery(self):
        group = event(3, dialog="chat99")
        await self.mirror.handle_event(self.link, group)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(await self.mirror.list_groups(self.link), [
            {"dialog_id": "chat99", "name": "Проект", "enabled": False},
        ])
        with patch("personal_mirror.time.time", return_value=116.75):
            self.assertTrue(await self.mirror.set_group(self.link, "chat99", True))
            self.assertTrue(await self.mirror.set_group(self.other, "chat99", True))
        with patch("personal_mirror.time.time", return_value=999):
            self.assertTrue(await self.mirror.set_group(self.link, "chat99", True))

        await self.mirror.handle_event(self.link, event(1, dialog="chat99", date=115))
        self.bot.send_message.assert_not_awaited()
        for link in (self.link, self.other, self.link):
            await self.mirror.handle_event(link, group)
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_message.await_args_list], [7001, 7002])
        self.assertEqual(self.bot.create_forum_topic.await_count, 2)

        await self.mirror.set_group(self.link, "chat99", False)
        for link in (self.link, self.other):
            self.bot.send_message.return_value = SimpleNamespace(message_id=25)
            await self.mirror.handle_event(link, event(4, message_id=101, dialog="chat99"))
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], 7002)
        quoted = telegram_message(7001, 10, 15)
        self.assertFalse(await self.mirror.reply(self.link, telegram_message(7001, 10, 50, quoted=quoted)))
        self.assertIn("выключена", self.bot.send_message.await_args.kwargs["text"])
        self.assertFalse(any(method == "im.message.add" for method, _ in self.requests))

        with patch("personal_mirror.time.time", return_value=140.75):
            await self.mirror.set_group(self.link, "chat99", True)
        self.bot.send_message.reset_mock()
        await self.mirror.handle_event(self.link, event(5, message_id=102, dialog="chat99", date=139))
        await self.mirror.handle_event(self.link, event(6, message_id=103, dialog="chat99", date=140))
        self.bot.send_message.assert_not_awaited()
        self.bot.send_message.return_value = SimpleNamespace(message_id=26)
        await self.mirror.handle_event(self.link, event(7, message_id=104, dialog="chat99", date=141))
        self.bot.send_message.assert_awaited_once()

    async def test_private_topic_own_message_reconnect_and_deleted_topic(self):
        await self.mirror.handle_event(self.link, event(1, author=52))
        self.bot.create_forum_topic.assert_not_awaited()
        await self.mirror.handle_event(self.link, event(2, message_id=101, date=100))
        await self.mirror.handle_event(self.link, event(3, message_id=102, date=101))
        self.bot.create_forum_topic.assert_not_awaited()
        await self.mirror.handle_event(self.link, event(4, message_id=103, date=102, text="[B]Привет[/B] & <друг>"))
        self.bot.create_forum_topic.assert_awaited_once_with(chat_id=7001, name="Сотрудник 24")
        self.assertIn("<b>Привет</b> &amp; &lt;друг&gt;", self.bot.send_message.await_args.kwargs["text"])

        self.mirror = await self.open_mirror()
        self.link.enabled_at = 130.3
        await self.mirror.handle_event(self.link, event(5, message_id=104, date=129))
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.bot.send_message.return_value = SimpleNamespace(message_id=16)
        await self.mirror.handle_event(self.link, event(6, message_id=105, author=52, date=131))
        self.assertTrue(self.bot.send_message.await_args.kwargs["disable_notification"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 10)

        self.bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=11)
        self.bot.send_message.side_effect = [
            BadRequest("Message thread not found"), SimpleNamespace(message_id=21),
        ]
        await self.mirror.handle_event(self.link, event(7, message_id=106, date=132))
        self.assertFalse(await self.mirror.owns_topic(self.link, 7001, 10))
        self.assertTrue(await self.mirror.owns_topic(self.link, 7001, 11))
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 11)

    async def test_quoted_reply_serializes_with_immediate_echo_and_duplicate(self):
        await self.mirror.handle_event(self.link, event(1))
        quoted = telegram_message(7001, 10, 15)
        reply = telegram_message(7001, 10, 50, quoted=quoted)
        echo_tasks = []

        def intercept(_request, method, _payload):
            if method == "im.message.add":
                echo_tasks.append(asyncio.create_task(
                    self.mirror.handle_event(self.link, event(2, message_id=200, author=52)),
                ))
            return None

        self.response = intercept
        self.assertEqual(await asyncio.gather(self.mirror.reply(self.link, reply), self.mirror.reply(self.link, reply)),
                         [True, True])
        await asyncio.gather(*echo_tasks)
        self.assertEqual(self.requests, [("im.message.add", {
            "DIALOG_ID": "24", "REPLY_ID": 100, "MESSAGE": "Ответ", "auth": "access-1",
        })])
        self.bot.send_message.assert_awaited_once()

        self.assertTrue(await self.mirror.edit_reply(self.link, telegram_message(7001, 10, 50, text="Правка", edit_at=170)))
        self.assertEqual(self.requests[-1], ("im.message.update", {
            "MESSAGE_ID": 200, "MESSAGE": "Правка", "auth": "access-1",
        }))
        await self.mirror.handle_event(self.link, event(3, message_id=200, author=52, update=True, text="Новая правка"))
        self.bot.edit_message_text.assert_not_awaited()

    async def test_cross_link_is_rejected_and_cross_thread_quote_stays_in_current_dialog(self):
        await self.mirror.handle_event(self.link, event(1))
        self.bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=11)
        self.bot.send_message.return_value = SimpleNamespace(message_id=19)
        await self.mirror.handle_event(self.link, event(2, message_id=101, dialog="25", author=25))
        quoted = telegram_message(7001, 10, 15)

        self.assertFalse(await self.mirror.reply(self.other, telegram_message(7001, 10, 50, quoted=quoted)))
        replacement_link = SimpleNamespace(id=3, telegram_user_id=7001, bitrix_user_id=62, enabled_at=110)
        self.assertFalse(await self.mirror.owns_topic(replacement_link, 7001, 10))
        self.assertFalse(await self.mirror.reply(replacement_link, telegram_message(7001, 10, 50, quoted=quoted)))
        self.assertFalse(await self.mirror.reply(self.link, telegram_message(7001, 10, 50, quoted=quoted, user_id=7002)))
        self.assertEqual(self.requests, [])
        self.assertTrue(await self.mirror.reply(self.link, telegram_message(7001, 11, 50, quoted=quoted)))
        self.assertEqual(self.requests, [("im.message.add", {
            "DIALOG_ID": "25", "MESSAGE": "Ответ", "auth": "access-1",
        })])

    async def test_plain_messages_send_to_private_and_enabled_group_topics(self):
        await self.mirror.handle_event(self.link, event(1))
        with patch("personal_mirror.time.time", return_value=116):
            self.assertTrue(await self.mirror.set_group(self.link, "chat99", True))
        self.bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=11)
        self.bot.send_message.return_value = SimpleNamespace(message_id=19)
        await self.mirror.handle_event(self.link, event(2, message_id=101, dialog="chat99"))
        for thread in (10, 11):
            self.assertTrue(await self.mirror.reply(self.link, telegram_message(7001, thread, 50 + thread)))
        self.assertEqual([params for method, params in self.requests if method == "im.message.add"], [
            {"DIALOG_ID": dialog, "MESSAGE": "Ответ", "auth": "access-1"} for dialog in ("24", "chat99")
        ])
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_file_reply_uploads_caption_once_and_suppresses_echo(self):
        await self.mirror.handle_event(self.link, event(1))
        quoted = telegram_message(7001, 10, 15)
        reply = telegram_message(
            7001, 10, 50, quoted=quoted, text=None, caption="Отчёт за неделю",
            document=Document("document", "unique", file_name="Отчёт.pdf"),
        )
        self.bot.get_file.return_value = SimpleNamespace(
            file_size=4, download_as_bytearray=AsyncMock(return_value=bytearray(b"file")),
        )
        self.assertTrue(await self.mirror.reply(self.link, reply))
        self.mirror = await self.open_mirror()
        self.assertTrue(await self.mirror.reply(self.link, reply))
        await self.mirror.handle_event(self.link, event(2, message_id=201, author=52, files=(23,)))
        self.bot.get_file.assert_awaited_once_with("document")
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(self.requests, [("im.v2.File.upload", {
            "auth": "access-1", "dialogId": "24",
            "fields": {"name": "Отчёт.pdf", "content": "ZmlsZQ==", "message": "Отчёт за неделю"},
        })])

    async def test_rejected_file_reply_reports_filename_and_sends_no_caption_separately(self):
        await self.mirror.handle_event(self.link, event(1))
        reply = telegram_message(
            7001, 10, 50, quoted=telegram_message(7001, 10, 15), text=None, caption="Подпись",
            document=Document("document", "unique", file_name="Отчёт.pdf"),
        )
        self.bot.get_file.return_value = SimpleNamespace(
            file_size=4, download_as_bytearray=AsyncMock(return_value=bytearray(b"file")),
        )
        self.response = lambda *_: httpx.Response(413)
        self.assertFalse(await self.mirror.reply(self.link, reply))
        self.assertIn("Отчёт.pdf", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 10)
        self.assertEqual([method for method, _ in self.requests], ["im.v2.File.upload"])

    async def test_incoming_media_caption_edit_and_duplicate_parts(self):
        await self.mirror.handle_event(self.link, event(1, files=(23, 24, 23), text="Снимок"))
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["filename"], "image.png")
        self.assertIn("Снимок", self.bot.send_photo.await_args.kwargs["caption"])
        self.assertEqual(self.bot.send_document.await_args.kwargs["filename"], "report.pdf")
        self.assertEqual(self.requests[0], (
            "im.v2.File.download", {"dialogId": "24", "fileId": 23, "auth": "access-1"},
        ))
        await self.mirror.handle_event(self.link, event(2, update=True, text="Новая подпись"))
        await self.mirror.handle_event(self.link, event(2, update=True, text="Новая подпись"))
        self.bot.edit_message_caption.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_caption.await_args.kwargs["message_id"], 16)
        self.assertIn("Новая подпись", self.bot.edit_message_caption.await_args.kwargs["caption"])

    async def test_bitrix_text_edits_ignore_stale_events_and_fall_back_to_literal_markup(self):
        await self.mirror.handle_event(self.link, event(1))
        self.bot.edit_message_text.side_effect = [
            BadRequest("Can't parse entities: invalid nesting"), True,
        ]
        await self.mirror.handle_event(self.link, event(3, update=True, text="[B][CODE]Правка[/CODE][/B]", date=122))
        await self.mirror.handle_event(self.link, event(2, update=True, text="Более старая правка", date=121))
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((edit["chat_id"], edit["message_id"]), (7001, 15))
        self.assertIn("[B][CODE]Правка[/CODE][/B]", edit["text"])

    async def test_partial_delivery_resumes_after_rate_limit_and_restart(self):
        incoming = event(1, files=(23, 24))
        self.bot.send_document.side_effect = [RetryAfter(1), SimpleNamespace(message_id=17)]
        with self.assertRaises(RetryAfter):
            await self.mirror.handle_event(self.link, incoming)
        self.mirror = await self.open_mirror()
        await self.mirror.handle_event(self.link, incoming)
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_document.await_count, 2)
        self.bot.create_forum_topic.assert_awaited_once()

    async def test_unknown_telegram_delivery_is_quarantined_across_restart(self):
        incoming = event(1, files=(23, 24))
        self.bot.send_photo.side_effect = TimedOut()
        with self.assertRaises(PersonalMirrorError) as first:
            await self.mirror.handle_event(self.link, incoming)
        self.assertTrue(first.exception.uncertain)
        self.mirror = await self.open_mirror()
        with self.assertRaises(PersonalMirrorError) as second:
            await self.mirror.handle_event(self.link, incoming)
        self.assertTrue(second.exception.uncertain)
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()

    async def test_unknown_topic_creation_does_not_block_the_next_message(self):
        self.bot.create_forum_topic.side_effect = [TimedOut(), SimpleNamespace(message_thread_id=10)]
        incoming = event(1)
        with self.assertRaises(PersonalMirrorError):
            await self.mirror.handle_event(self.link, incoming)
        self.mirror = await self.open_mirror()
        with self.assertRaises(PersonalMirrorError):
            await self.mirror.handle_event(self.link, incoming)
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

        await self.mirror.handle_event(self.link, event(2, message_id=101, text="Следующее сообщение"))
        self.assertEqual(self.bot.create_forum_topic.await_count, 2)
        self.bot.send_message.assert_awaited_once()
        self.assertIn("Следующее сообщение", self.bot.send_message.await_args.kwargs["text"])

    async def test_unknown_bitrix_send_is_not_replayed_after_restart(self):
        await self.mirror.handle_event(self.link, event(1))
        reply = telegram_message(7001, 10, 50, quoted=telegram_message(7001, 10, 15))

        def timeout(request, method, _payload):
            if method == "im.message.add":
                raise httpx.ReadTimeout("mocked timeout", request=request)

        self.response = timeout
        self.assertFalse(await self.mirror.reply(self.link, reply))
        self.mirror = await self.open_mirror()
        self.assertFalse(await self.mirror.reply(self.link, reply))
        self.assertEqual(len(self.requests), 1)
        self.assertIn("не подтвердил", self.bot.send_message.await_args.kwargs["text"])

    async def test_unknown_bitrix_edit_is_not_replayed_after_restart(self):
        await self.mirror.handle_event(self.link, event(1))
        await self.mirror.reply(self.link, telegram_message(7001, 10, 50, quoted=telegram_message(7001, 10, 15)))
        edited = telegram_message(7001, 10, 50, text="Правка", edit_at=160)

        def gateway_error(_request, method, _payload):
            if method == "im.message.update":
                return httpx.Response(502, json={"error": "TIMEOUT"})

        self.response = gateway_error
        self.assertFalse(await self.mirror.edit_reply(self.link, edited))
        self.mirror = await self.open_mirror()
        self.assertFalse(await self.mirror.edit_reply(self.link, edited))
        self.assertEqual([method for method, _ in self.requests], ["im.message.add", "im.message.update"])

    async def test_group_listing_paginates_and_ignores_duplicate_and_personal_dialogs(self):
        def paginate(_request, method, payload):
            if method == "im.recent.list":
                offset = payload["OFFSET"]
                items = [{"id": "chat99", "chat_id": 99, "type": "chat", "title": "Проект"}]
                if offset == 50:
                    items.extend([
                        {"id": "chat105", "chat_id": 105, "type": "chat", "title": "Команда"},
                        {"id": 24, "chat_id": 9, "type": "user", "title": "Сотрудник"},
                    ])
                return httpx.Response(200, json={"result": {"items": items, "hasMore": offset == 0}})

        self.response = paginate
        self.assertEqual(await self.mirror.list_groups(self.link), [
            {"dialog_id": "chat99", "name": "Проект", "enabled": False},
            {"dialog_id": "chat105", "name": "Команда", "enabled": False},
        ])
        self.assertEqual([payload["OFFSET"] for _, payload in self.requests], [0, 50])

    async def test_unavailable_attachment_delivers_text_and_never_fetches_foreign_origin(self):
        def foreign_url(_request, method, _payload):
            if method == "im.v2.File.download":
                return httpx.Response(200, json={"result": {"downloadUrl": "https://foreign.example/file"}})

        self.response = foreign_url
        await self.mirror.handle_event(self.link, event(1, files=(23,), text="Текст"))
        self.assertEqual([method for method, _ in self.requests], ["im.v2.File.download"])
        self.assertIn("Текст", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("№23", self.bot.send_message.await_args.kwargs["text"])

    async def test_database_cannot_be_reused_for_another_portal(self):
        self.auth.portal_url = "https://other.example"
        with self.assertRaisesRegex(PersonalMirrorError, "PERSONAL_MIRROR_PORTAL_CHANGED"):
            await self.open_mirror()


if __name__ == "__main__":
    unittest.main()
