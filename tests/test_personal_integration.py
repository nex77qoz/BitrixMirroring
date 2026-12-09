from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet

from main import _build_application, _build_http_app
from personal_auth import PersonalAuthError
from personal_runtime import CALLBACK_PATH, PersonalSettings
from tests.helpers import make_settings


PORTAL = "https://portal.example"
TELEGRAM = "https://api.telegram.org"
BOT = {"id": 100, "is_bot": True, "first_name": "Pilot", "username": "pilot_bot"}
GROUP = {"id": 777, "dialogId": "chat777", "type": "chat", "name": "Shared group"}


def group_event(event_id, message_id, text, timestamp):
    date = datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")
    return {
        "eventId": event_id,
        "type": "ONIMV2MESSAGEADD",
        "date": date,
        "data": {
            "chat": GROUP,
            "message": {"id": message_id, "chatId": GROUP["id"], "authorId": 90, "text": text, "date": date},
            "user": {"id": 90, "name": "Colleague"},
        },
    }


class PersonalPilotIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        deny_network = AssertionError("Integration test attempted a real network connection")
        for operation in ("connect", "connect_ex"):
            self.enterContext(patch(f"socket.socket.{operation}", side_effect=deny_network))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = PersonalSettings(
            PORTAL, "local.test", "test-secret", f"https://mirror.example{CALLBACK_PATH}",
            Fernet.generate_key().decode(), str(Path(directory.name) / "personal.sqlite3"),
        )
        self.settings = make_settings(telegram_bot_token="100:test")
        self.pages = {}
        self.polls = []
        self.subscriptions = []
        self.refreshes = []
        self.topics = []
        self.messages = []
        self.confirmations = {}

    def provider(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.assertEqual(request.method, "POST")
        if url.host == "oauth.bitrix.info":
            self.assertEqual(url.path, "/oauth/token/")
            form = parse_qs(request.content.decode())
            refresh = form["grant_type"] == ["refresh_token"]
            user = int(form["refresh_token" if refresh else "code"][0].split("-")[-1])
            if refresh:
                self.refreshes.append(user)
            return httpx.Response(200, json={
                "access_token": f"{'refreshed' if refresh else 'login'}-{user}",
                "refresh_token": f"refresh-{user}", "expires_in": 3600 if refresh else 20,
                "member_id": "test-portal", "user_id": user, "client_endpoint": f"{PORTAL}/rest/",
            })
        if url.host == "portal.example":
            data = json.loads(request.content)
            token = data["auth"]
            user = int(token.split("-")[-1])
            if url.path == "/rest/profile":
                result = {"ID": str(user), "NAME": f"Employee {user}"}
            elif url.path == "/rest/im.v2.Event.subscribe":
                self.subscriptions.append(user)
                result = True
            elif url.path == "/rest/im.recent.list":
                result = {"items": [
                    {"type": "chat", "id": GROUP["dialogId"], "chat_id": GROUP["id"], "title": GROUP["name"]},
                ], "hasMore": False}
            else:
                self.assertEqual(url.path, "/rest/im.v2.Event.get")
                self.assertEqual(token, f"refreshed-{user}")
                offset = data["offset"]
                self.polls.append((user, offset))
                events = self.pages.pop((user, offset), [])
                result = {
                    "events": events, "hasMore": False,
                    "nextOffset": events[-1]["eventId"] + 1 if events else offset,
                }
            return httpx.Response(200, json={"result": result})

        self.assertEqual(str(url.copy_with(path="/")), f"{TELEGRAM}/")
        method = url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            result = BOT
        else:
            form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            chat_id = int(form["chat_id"])
            if method == "createForumTopic":
                thread_id = 300 + len(self.topics)
                self.topics.append((chat_id, form["name"], thread_id))
                result = {"message_thread_id": thread_id, "name": form["name"], "icon_color": 7322096}
            else:
                self.assertEqual(method, "sendMessage")
                if "reply_markup" in form:
                    self.assertEqual(int(form["message_thread_id"]), chat_id + 100)
                    keyboard = json.loads(form["reply_markup"])["inline_keyboard"]
                    self.confirmations[chat_id] = keyboard[0][0]["callback_data"].removeprefix("pm:confirm:")
                else:
                    self.messages.append((chat_id, int(form["message_thread_id"]), form["text"]))
                result = {"message_id": 500 + len(self.messages), "date": 1700000000,
                          "chat": {"id": chat_id, "type": "private"}}
        return httpx.Response(200, json={"ok": True, "result": result})

    async def start(self):
        client_type = httpx.AsyncClient

        def mocked_client(**kwargs):
            kwargs["transport"] = httpx.MockTransport(self.provider)
            return client_type(**kwargs)

        with patch("httpx.AsyncClient", side_effect=mocked_client):
            app = _build_application(self.settings, Mock(), Mock(), with_callbacks=False, personal_config=self.config)
        self.addAsyncCleanup(app.shutdown)
        await app.initialize()
        await app.start()
        self.addAsyncCleanup(app.stop)
        runtime = app.bot_data["personal_runtime"]
        self.addAsyncCleanup(runtime.stop)
        runtime.mirror.bitrix.http = runtime.client
        # Drive one worker iteration at a time so restart points are deterministic.
        with patch.object(runtime, "_supervise", new=AsyncMock()):
            await runtime.start()
        web_app = _build_http_app(self.settings, app, Mock())
        return runtime, web_app

    async def connect(self, runtime, web_app, telegram_user, bitrix_user):
        authorization = await runtime.auth.begin(telegram_user, message_thread_id=telegram_user + 100)
        state = parse_qs(urlsplit(authorization).query)["state"][0]
        async with httpx.AsyncClient(
            base_url="https://mirror.example", transport=httpx.ASGITransport(app=web_app),
        ) as client:
            response = await client.get(CALLBACK_PATH, params={"state": state, "code": f"code-{bitrix_user}"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(await runtime.store.active_link(telegram_user))
        link = await runtime.confirm(telegram_user, self.confirmations.pop(telegram_user))
        await runtime.inbox.open_generation(link)
        return link

    async def test_shared_group_resumes_across_restart_and_same_pair_reconnect(self):
        runtime, web_app = await self.start()
        first = await self.connect(runtime, web_app, 301, 41)
        second = await self.connect(runtime, web_app, 302, 42)
        self.assertEqual(self.subscriptions, [41, 42])
        for link in (first, second):
            self.assertFalse((await runtime.mirror.list_groups(link))[0]["enabled"])
            self.assertTrue(await runtime.mirror.set_group(link, GROUP["dialogId"], True))

        date = datetime.now(timezone.utc).timestamp() + 2
        shared = group_event(5, 600, "For both", date)
        self.pages[41, 0] = [shared]
        self.pages[42, 0] = [dict(shared, eventId=8)]
        for link in (first, second):
            await runtime._poll_once(link)
        self.assertEqual(self.refreshes, [41, 42])
        self.assertEqual(self.messages, [])

        # One process stops after claim. The other delivery already reached Telegram
        # and persisted its message mapping before the inbox was marked finished.
        claimed, _, _ = await runtime.inbox.claim(first)
        self.assertEqual(claimed["id"], 5)
        sent, _, _ = await runtime.inbox.claim(second)
        await runtime.mirror.handle_event(second, sent)
        await runtime.stop()

        runtime, web_app = await self.start()
        for link in (first, second):
            self.assertEqual(link, await runtime.store.active_link(link.telegram_user_id))
            await runtime.inbox.open_generation(link)
            await runtime._poll_once(link)
            await runtime._poll_once(link)
        self.assertEqual(self.polls, [(41, 0), (42, 0), (41, 6), (42, 9)])
        self.assertEqual([(chat, thread) for chat, thread, _ in self.messages], [(302, 300), (301, 301)])
        self.assertTrue(all("For both" in text for _, _, text in self.messages))

        await runtime.mirror.set_group(first, GROUP["dialogId"], False)
        followup = group_event(9, 601, "Second link only", date)
        self.pages[41, 6] = [followup]
        self.pages[42, 9] = [followup]
        for link in (first, second):
            await runtime._poll_once(link)
            await runtime._poll_once(link)
        self.assertEqual(len(self.messages), 3)
        self.assertEqual(self.messages[-1][:2], (302, 300))
        self.assertIn("Second link only", self.messages[-1][2])

        self.pages[42, 10] = [group_event(10, 602, "Pending at disconnect", date)]
        await runtime._poll_once(second)
        self.assertEqual(await runtime.inbox.position(second), 11)
        self.assertTrue(await runtime.disconnect(302))
        self.assertIsNone(await runtime.store.active_link(302))
        with self.assertRaises(PersonalAuthError) as disconnected:
            await runtime.auth.get_access_token(second)
        self.assertEqual(disconnected.exception.code, "inactive_link")
        self.assertEqual(await runtime.inbox.claim(second), (None, 0, 0))
        self.assertEqual(await runtime.inbox.position(first), 10)
        restored = await self.connect(runtime, web_app, 302, 42)
        self.assertEqual(restored.id, second.id)
        self.assertGreater(restored.enabled_at, second.enabled_at)
        self.assertEqual(await runtime.inbox.position(restored), 0)
        self.pages[42, 0] = [
            group_event(10, 602, "Old history", second.enabled_at - 1),
            group_event(11, 603, "After reconnect", restored.enabled_at + 2),
        ]
        await runtime._poll_once(restored)
        await runtime._poll_once(restored)
        await runtime._poll_once(restored)
        self.assertEqual(len(self.messages), 4)
        self.assertEqual(self.messages[-1][:2], (302, 300))
        self.assertIn("After reconnect", self.messages[-1][2])
        self.assertEqual(self.topics, [(302, GROUP["name"], 300), (301, GROUP["name"], 301)])
