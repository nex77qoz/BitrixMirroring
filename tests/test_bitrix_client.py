from __future__ import annotations

import unittest
import json
from unittest.mock import AsyncMock, patch

import httpx

from bitrix_client import BitrixClient, BitrixAPIError
from tests.helpers import make_settings


class BitrixClientTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = BitrixClient(make_settings())
        self.addAsyncCleanup(self.client.close)

    async def test_send_message_returns_message_id(self) -> None:
        self.client._call = AsyncMock(return_value={"result": {"id": 321}})
        message_id = await self.client.send_message("hello", dialog_id="chat42", reply_id=9)
        self.assertEqual(message_id, 321)
        self.client._call.assert_awaited_once()

    async def test_set_message_like_ignores_duplicate_errors(self) -> None:
        self.client._call = AsyncMock(side_effect=RuntimeError("Bitrix error: REACTION_ALREADY_SET"))
        await self.client.set_message_like(10, liked=True)

    async def test_get_messages_page_parses_snapshot(self) -> None:
        self.client._call = AsyncMock(
            return_value={
                "result": {
                    "messages": [
                        {"id": 5, "author_id": "11", "text": "b", "params": {"FILE_ID": "2"}},
                        {"id": 4, "author_id": 10, "text": "a", "params": {"LIKE": ["9"]}},
                    ],
                    "users": [{"id": 10, "name": "Alice"}],
                    "files": {"2": {"id": 2, "name": "doc.txt"}},
                }
            }
        )
        snapshot = await self.client.get_messages_page(dialog_id="chat42", limit=2)
        self.assertEqual([item.message_id for item in snapshot.messages], [4, 5])
        self.assertEqual(snapshot.users_by_id[10].display_name, "Alice")
        self.assertEqual(snapshot.files_by_id[2].name, "doc.txt")

    async def test_get_recent_messages_combines_pages(self) -> None:
        self.client._call = AsyncMock(
            side_effect=[
                {
                    "result": {
                        "messages": [{"id": 7, "text": "w"}, {"id": 8, "text": "x"}],
                        "users": [{"id": 1, "name": "Alice"}],
                        "files": [],
                    }
                },
                {
                    "result": {
                        "messages": [{"id": 9, "text": "y"}, {"id": 10, "text": "z"}],
                        "users": [{"id": 2, "name": "Bob"}],
                        "files": [],
                    }
                },
            ]
        )
        with patch("bitrix_client.BITRIX_MESSAGES_PAGE_LIMIT", 2):
            snapshot = await self.client.get_recent_messages(dialog_id="chat42", limit_total=4)
        self.assertEqual([item.message_id for item in snapshot.messages], [7, 8, 9, 10])
        self.assertEqual(sorted(snapshot.users_by_id), [1, 2])


class BotV2ClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.responses = []
        self.client = BitrixClient(make_settings(bitrix_event_mode="fetch"))
        await self.client._client.aclose()
        def respond(request):
            self.calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return httpx.Response(item[0], json=item[1])
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(self.client.close)

    async def test_bot_ownership_requires_extended_result(self):
        self.responses = [(200, {"result": {"bot": {"id": 7, "type": "supervisor"}}})]
        with self.assertRaisesRegex(ValueError, "does not prove ownership"):
            await self.client.validate_bot()

    async def test_fetch_validates_type_mode_and_reactions(self):
        good = {"id": 7, "type": "supervisor", "eventMode": "fetch", "isReactionsEnabled": True}
        for changes in [{"type": "bot"}, {"eventMode": "webhook"}, {"isReactionsEnabled": False}]:
            self.responses = [(200, {"result": {"bot": {**good, **changes}}})]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self.client.validate_bot()
        self.responses = [(200, {"result": {"bot": good}})]
        self.assertEqual((await self.client.validate_bot())["id"], 7)

    async def test_events_and_context_use_explicit_token_and_no_user_events(self):
        self.responses = [(200, {"result": {"events": [], "nextOffset": 22, "hasMore": False}}),
                          (200, {"result": {"message": {"id": 4, "authorId": 8, "params": []}}}),
                          (200, {"result": {"messages": []}})]
        await self.client.get_events(offset=22, limit=50)
        await self.client.get_bot_message(4)
        await self.client.get_bot_message_context(4)
        self.assertEqual([name for name, _ in self.calls],
                         ["imbot.v2.Event.get", "imbot.v2.Chat.Message.get", "imbot.v2.Chat.Message.getContext"])
        for _, body in self.calls:
            self.assertEqual(body["botToken"], "bot-token")
            self.assertEqual(body["botId"], 7)
        self.assertFalse(self.calls[0][1]["withUserEvents"])

    async def test_http_400_bot_access_error_has_safe_code(self):
        self.responses = [(400, {"error": "BOT_OWNERSHIP_ERROR", "error_description": "sensitive remote text"})]
        with self.assertRaises(BitrixAPIError) as caught:
            await self.client.get_bot_message(4)
        self.assertEqual(str(caught.exception), "BOT_OWNERSHIP_ERROR")
        self.assertTrue(caught.exception.delivery_rejected)

    async def test_ambiguous_send_is_not_retried_and_error_hides_webhook(self):
        self.responses = [httpx.ReadTimeout("failed https://example.org/rest/1/secret")]
        with self.assertRaises(BitrixAPIError) as caught:
            await self.client.send_message("hello", dialog_id="chat42")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(str(caught.exception), "ReadTimeout")

    async def test_fetch_cannot_fall_back_to_user_history(self):
        with self.assertRaisesRegex(RuntimeError, "history is disabled"):
            await self.client.get_messages_page(dialog_id="chat42")
        self.assertEqual(self.calls, [])

    async def test_v2_nested_boolean_for_reaction_and_edit(self):
        self.responses = [(200, {"result": {"result": True}})] * 3
        await self.client.set_message_like(10, liked=True)
        await self.client.set_message_like(10, liked=False)
        await self.client.update_message(message_id=10, text="edited")
        self.assertEqual(len(self.calls), 3)

    async def test_attachment_keeps_filename_and_mime_from_download_response(self):
        def respond(request):
            if request.method == "POST":
                return httpx.Response(200, json={"result": {"downloadUrl": "https://files.example.org/download"}})
            return httpx.Response(200, content=b"a small file", headers={
                "Content-Disposition": 'attachment; filename="report.txt"', "Content-Type": "text/plain"})
        await self.client._client.aclose()
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        body, info = await self.client.download_bot_attachment(123)
        self.assertEqual(body, b"a small file")
        self.assertEqual(info.name, "report.txt")
        self.assertEqual(info.mime_type, "text/plain")
