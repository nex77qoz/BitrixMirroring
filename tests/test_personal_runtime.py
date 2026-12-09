from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from telegram import Bot, Update
from telegram.error import RetryAfter
from telegram.ext import ApplicationHandlerStop

from bitrix_events import EventContractError
from main import _build_http_app, _run_combined_runtime, main
from personal_events import PersonalInbox, UserEventClient
from personal_handlers import on_personal_message
from personal_runtime import CALLBACK_PATH, OAUTH_FIELDS, PersonalCallbackAccessFilter, PersonalRuntime, PersonalSettings
from tests.helpers import make_settings


PORTAL = "https://portal.example"
CONFIG = PersonalSettings(
    PORTAL, "local.test", "client-secret", f"https://mirror.example{CALLBACK_PATH}", "token-key", "unused",
)
USER = SimpleNamespace(id=1, enabled_at=100.25, telegram_user_id=1234, bitrix_user_id=79)


def event(event_id: int, date: str = "1970-01-01T00:01:41Z") -> dict:
    return {"eventId": event_id, "type": "ONIMV2MESSAGEADD", "date": date, "data": {"message": {"id": 591}}}


def events_page(*events: dict, next_offset: int, has_more: bool = False) -> dict:
    return {"events": list(events), "nextOffset": next_offset, "hasMore": has_more}


class PersonalSettingsTests(unittest.TestCase):
    def test_oauth_only_startup_does_not_create_legacy_client(self) -> None:
        values = dict(zip(OAUTH_FIELDS, (PORTAL, "local.test", "secret", CONFIG.redirect_uri, "fernet-key")))
        with (
            patch.dict("os.environ", {**values, "PERSONAL_ONLY": "true", "TELEGRAM_BOT_TOKEN": "100:test"}, clear=True),
            patch("main.load_dotenv"),
            patch("main.BitrixClient") as legacy_client,
            patch("main._run_combined_runtime", new_callable=AsyncMock) as runtime,
        ):
            main()
        settings, bitrix, mirror = runtime.await_args.args
        self.assertEqual(settings.chat_mappings, ())
        self.assertIsNone(bitrix)
        self.assertIsNone(mirror)
        legacy_client.assert_not_called()

    def test_oauth_only_http_app_exposes_callback_and_omits_legacy_routes(self) -> None:
        async def callback():
            return {"oauth": True}

        application = SimpleNamespace(bot_data={"personal_runtime": SimpleNamespace(oauth_callback=callback)})
        with TestClient(_build_http_app(make_settings(), application, None)) as client:
            self.assertEqual(client.get(CALLBACK_PATH).json(), {"oauth": True})
            self.assertFalse(client.get("/health").json()["forwarding_enabled"])
            self.assertEqual(client.get("/internal/bitrix/events").status_code, 404)

    def test_feature_is_optional_and_partial_configuration_is_rejected(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(PersonalSettings.from_env())
        with patch.dict("os.environ", {OAUTH_FIELDS[2]: "do-not-log-this"}, clear=True):
            with self.assertRaisesRegex(ValueError, "Missing") as raised:
                PersonalSettings.from_env()
            self.assertNotIn("do-not-log-this", str(raised.exception))

    def test_valid_config_requires_https_and_exact_callback_path(self) -> None:
        values = dict(zip(OAUTH_FIELDS, (PORTAL, "local.test", "secret", CONFIG.redirect_uri, "fernet-key")))
        with patch.dict("os.environ", values, clear=True):
            self.assertEqual(PersonalSettings.from_env().db_path, "personal_mirror.sqlite3")
            self.assertNotIn("fernet-key", repr(PersonalSettings.from_env()))
            self.assertNotIn("secret", repr(PersonalSettings.from_env()))
        for value in ("http://mirror.example" + CALLBACK_PATH, CONFIG.redirect_uri + "/", CONFIG.redirect_uri + "?"):
            with patch.dict("os.environ", {**values, OAUTH_FIELDS[3]: value}, clear=True):
                with self.assertRaisesRegex(ValueError, OAUTH_FIELDS[3]):
                    PersonalSettings.from_env()


class PersonalEventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "personal.sqlite3")
        self.inbox = PersonalInbox(self.path)
        self.inbox.acquire()
        self.addCleanup(self.inbox.release)
        await self.inbox.initialize(PORTAL)
        await self.inbox.open_generation(USER)

    async def test_only_one_consumer_and_database_is_bound_to_portal(self) -> None:
        other = PersonalInbox(self.path)
        with self.assertRaisesRegex(RuntimeError, "Another process"):
            other.acquire()
        self.assertEqual(Path(self.path).stat().st_mode & 0o777, 0o600)
        self.inbox.release()
        other.acquire()
        self.addCleanup(other.release)
        with self.assertRaisesRegex(ValueError, "another Bitrix24 portal"):
            await other.initialize("https://other.example")

    async def test_bad_page_leaves_inbox_and_offset_untouched(self) -> None:
        malformed = {**event(78), "date": "unknown"}
        with self.assertRaises(EventContractError):
            await self.inbox.persist_page(USER, 0, events_page(event(77), malformed, next_offset=79))
        self.assertEqual(await self.inbox.position(USER), 0)
        self.assertEqual(await self.inbox.claim(USER), (None, 0, 0))

    async def test_persist_before_ack_and_resume_after_claim_only_crash(self) -> None:
        await self.inbox.persist_page(USER, 0, events_page(event(77), next_offset=78))
        first, _, _ = await self.inbox.claim(USER)
        self.assertEqual(first["id"], 77)
        self.assertNotIn("eventId", first)
        self.inbox.release()
        restarted = PersonalInbox(self.path)
        restarted.acquire()
        self.addCleanup(restarted.release)
        await restarted.initialize(PORTAL)
        self.assertEqual(await restarted.position(USER), 78)
        replayed, attempts, _ = await restarted.claim(USER)
        self.assertEqual(replayed, first)
        self.assertEqual(attempts, 2)

    async def test_two_accounts_and_reconnect_have_isolated_cursors(self) -> None:
        colleague = SimpleNamespace(id=2, enabled_at=99, telegram_user_id=4321, bitrix_user_id=97)
        await self.inbox.open_generation(colleague)
        await self.inbox.persist_page(USER, 0, events_page(event(77), next_offset=78))
        await self.inbox.persist_page(colleague, 0, events_page(event(77), next_offset=78))
        reconnected = SimpleNamespace(**{**vars(USER), "enabled_at": 200.5})
        await self.inbox.open_generation(reconnected)
        self.assertEqual(await self.inbox.position(reconnected), 0)
        with self.assertRaises(EventContractError):
            await self.inbox.position(USER)
        self.assertEqual(await self.inbox.claim(USER), (None, 0, 0))
        self.assertEqual(await self.inbox.position(colleague), 78)
        self.assertEqual((await self.inbox.claim(colleague))[0]["id"], 77)

        old = event(77)
        ambiguous = event(78, "1970-01-01T00:03:20Z")
        current = event(79, "1970-01-01T00:03:21Z")
        await self.inbox.persist_page(reconnected, 0, events_page(old, ambiguous, current, next_offset=80))
        self.assertEqual((await self.inbox.claim(reconnected))[0]["id"], 79)

    async def test_worker_reschedules_a_rejected_send_but_never_retries_an_unknown_outcome(self) -> None:
        runtime = PersonalRuntime.__new__(PersonalRuntime)
        runtime._poll_interval = 2
        runtime.inbox = self.inbox
        runtime.mirror = SimpleNamespace(handle_event=AsyncMock(side_effect=[RetryAfter(2), OSError("private payload")]))
        runtime.events = SimpleNamespace(get_page=AsyncMock(return_value=events_page(next_offset=78)))
        await self.inbox.persist_page(USER, 0, events_page(event(77), next_offset=78))
        with patch("personal_events.time.time", return_value=1000):
            self.assertEqual(await runtime._poll_once(USER), 2)
            self.assertEqual(await runtime._poll_once(USER), 2)
        with patch("personal_events.time.time", return_value=1002), self.assertLogs("personal_runtime") as logs:
            await runtime._poll_once(USER)
            await runtime._poll_once(USER)
        self.assertNotIn("private payload", " ".join(logs.output))
        self.assertEqual(runtime.mirror.handle_event.await_count, 2)
        runtime.events.get_page.assert_awaited_once_with(USER, 78)

    async def test_worker_retries_a_local_storage_error_before_retiring_the_event(self) -> None:
        runtime = PersonalRuntime.__new__(PersonalRuntime)
        runtime.inbox = self.inbox
        runtime.mirror = SimpleNamespace(handle_event=AsyncMock(side_effect=[sqlite3.OperationalError("locked"), None]))
        await self.inbox.persist_page(USER, 0, events_page(event(77), next_offset=78))
        with patch("personal_events.time.time", return_value=1000):
            self.assertEqual(await runtime._poll_once(USER), 2)
            self.assertEqual(await runtime._poll_once(USER), 2)
        with patch("personal_events.time.time", return_value=1002):
            self.assertEqual(await runtime._poll_once(USER), 0)
        self.assertEqual(runtime.mirror.handle_event.await_count, 2)
        self.assertEqual(await self.inbox.claim(USER), (None, 0, 0))

    async def test_provider_request_uses_user_oauth_as_json_and_persisted_offset(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), f"{PORTAL}/rest/im.v2.Event.get")
            self.assertEqual(json.loads(request.content), {"auth": "member-token", "offset": 9, "limit": 50})
            return httpx.Response(200, json={"result": events_page(next_offset=9)})

        auth = SimpleNamespace(get_access_token=AsyncMock(return_value="member-token"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            result = await UserEventClient(PORTAL, auth, client).get_page(USER, 9)
        self.assertEqual(result["nextOffset"], 9)
        auth.get_access_token.assert_awaited_once_with(USER)


class PersonalCallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = PersonalRuntime.__new__(PersonalRuntime)
        self.runtime.config = CONFIG
        self.runtime.auth = SimpleNamespace(callback=AsyncMock(return_value=SimpleNamespace(
            telegram_user_id=1234, name="Test Bitrix User", confirmation_token="telegram-confirmation",
            message_thread_id=35,
        )))
        self.runtime.bot = SimpleNamespace(send_message=AsyncMock())
        self.app = SimpleNamespace(bot_data={"personal_runtime": self.runtime})
        self.client = TestClient(_build_http_app(make_settings(), self.app, Mock()))

    def test_callback_requests_confirmation_and_browser_response_contains_no_credentials(self) -> None:
        response = self.client.get(CALLBACK_PATH, params={"state": "oauth-state", "code": "oauth-code"})
        self.assertEqual(response.status_code, 200)
        self.runtime.auth.callback.assert_awaited_once_with("oauth-state", "oauth-code")
        sent = self.runtime.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 1234)
        self.assertEqual(sent["message_thread_id"], 35)
        self.assertIn("Test Bitrix User", sent["text"])
        self.assertIn("portal.example", sent["text"])
        self.assertEqual(sent["reply_markup"].inline_keyboard[0][0].callback_data, "pm:confirm:telegram-confirmation")
        for value in ("oauth-state", "oauth-code", "telegram-confirmation", "Test Bitrix User"):
            self.assertNotIn(value, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

    def test_duplicate_inputs_do_not_reach_auth_and_exception_text_is_suppressed(self) -> None:
        response = self.client.get(CALLBACK_PATH, params=[("state", "a"), ("state", "b"), ("code", "c")])
        self.assertEqual(response.status_code, 400)
        self.runtime.auth.callback.assert_not_awaited()
        self.runtime.auth.callback.side_effect = RuntimeError("sensitive-code data")
        with self.assertLogs("personal_runtime", level=logging.INFO) as logs:
            response = self.client.get(CALLBACK_PATH, params={"state": "oauth-state", "code": "oauth-code"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("sensitive-code", " ".join(logs.output) + response.text)

    def test_reserved_callback_access_log_is_filtered_even_when_disabled(self) -> None:
        access_filter = PersonalCallbackAccessFilter()
        for target, permitted in (
            (f"{CALLBACK_PATH}?code=example&state=example", False),
            (f"{CALLBACK_PATH}/?code=example&state=example", False),
            ("/health", True),
        ):
            record = logging.LogRecord(
                "uvicorn.access", logging.INFO, "", 1, '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1:8080", "GET", target, "1.1", 404), None,
            )
            self.assertEqual(access_filter.filter(record), permitted)


class PersonalRuntimeRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_runtime_oauth_confirmation_starts_user_queue_and_delivers_to_topic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = replace(CONFIG, db_path=f"{directory}/personal.sqlite3", token_key=Fernet.generate_key().decode())
            telegram = SimpleNamespace(
                create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=35)),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=421)),
            )
            runtime = PersonalRuntime(config, make_settings(), telegram)
            acknowledged = asyncio.Event()

            async def get_page(link, offset):
                if offset:
                    self.assertEqual(offset, 78)
                    acknowledged.set()
                    return events_page(next_offset=78)
                item = event(77, datetime.fromtimestamp(link.enabled_at + 1, tz=timezone.utc).isoformat())
                item["data"] = {
                    "message": {"id": 591, "chatId": 81, "authorId": 55, "text": "Test message"},
                    "chat": {"id": 81, "type": "private", "dialogId": "55"},
                    "user": {"id": 55, "name": "Colleague"},
                }
                return events_page(item, next_offset=78)

            provider_replies = {
                "/oauth/token/": {
                    "access_token": "private-access", "refresh_token": "private-refresh",
                    "client_endpoint": f"{PORTAL}/rest/", "member_id": "member", "expires_in": 3600,
                },
                "/rest/profile": {"result": {"ID": "79", "NAME": "Connected User"}},
                "/rest/im.v2.Event.subscribe": {"result": True},
            }

            async def provider_post(url, **data):
                return provider_replies[urlsplit(url).path]

            with (
                patch.object(runtime.auth, "_post", side_effect=provider_post) as oauth,
                patch.object(runtime.events, "get_page", side_effect=get_page),
            ):
                try:
                    await runtime.start()
                    url = await runtime.auth.begin(USER.telegram_user_id)
                    state = parse_qs(urlsplit(url).query)["state"][0]
                    pending = await runtime.auth.callback(state, "private-code")
                    self.assertIsNone(await runtime.store.active_link(USER.telegram_user_id))
                    link = await runtime.confirm(USER.telegram_user_id, pending.confirmation_token)
                    await asyncio.wait_for(acknowledged.wait(), timeout=3)
                    self.assertEqual(await runtime.inbox.position(link), 78)
                    telegram.create_forum_topic.assert_awaited_once_with(chat_id=USER.telegram_user_id, name="Colleague")
                    telegram.send_message.assert_awaited_once()
                    self.assertEqual(telegram.send_message.await_args.kwargs["message_thread_id"], 35)
                    self.assertIn("Test message", telegram.send_message.await_args.kwargs["text"])
                    self.assertEqual(oauth.await_args.args[0], f"{PORTAL}/rest/im.v2.Event.subscribe")
                finally:
                    await runtime.stop()

    async def test_combined_runtime_activates_pilot_in_polling_and_webhook_modes(self) -> None:
        for use_webhook in (False, True):
            with self.subTest(use_webhook=use_webhook):
                settings = replace(make_settings(), telegram_webhook_enabled=use_webhook)
                runtime = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
                runtime.oauth_callback = PersonalRuntime.oauth_callback.__get__(runtime)
                app = SimpleNamespace(
                    bot_data={"personal_runtime": runtime},
                    initialize=AsyncMock(), start=AsyncMock(), stop=AsyncMock(), shutdown=AsyncMock(),
                    updater=SimpleNamespace(start_polling=AsyncMock(), stop=AsyncMock(), running=True),
                    bot=SimpleNamespace(set_webhook=AsyncMock(), delete_webhook=AsyncMock()),
                )
                mirror = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
                bitrix = SimpleNamespace(close=AsyncMock())
                with (
                    patch("main._build_application", return_value=app),
                    patch("main.uvicorn.Config") as uvicorn_config,
                    patch("main.uvicorn.Server", return_value=SimpleNamespace(serve=AsyncMock())),
                    patch("main._verify_telegram_webhook", return_value={"pending_update_count": 0, "ip_address": None}),
                    patch.dict("os.environ", {"UVICORN_LOG_LEVEL": "trace"}),
                ):
                    await _run_combined_runtime(settings, bitrix, mirror, personal_config=CONFIG)
                runtime.start.assert_awaited_once()
                runtime.stop.assert_awaited_once()
                self.assertFalse(uvicorn_config.call_args.kwargs["access_log"])
                self.assertEqual(uvicorn_config.call_args.kwargs["log_level"], "debug")
                self.assertEqual(app.bot.set_webhook.await_count, int(use_webhook))
                self.assertEqual(app.updater.start_polling.await_count, int(not use_webhook))

    async def test_only_own_active_private_topic_reaches_reply_or_edit(self) -> None:
        runtime = SimpleNamespace(
            store=SimpleNamespace(active_link=AsyncMock(return_value=USER)),
            mirror=SimpleNamespace(owns_topic=AsyncMock(return_value=True), reply=AsyncMock(), edit_reply=AsyncMock()),
            locks={USER.telegram_user_id: asyncio.Lock()},
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"personal_runtime": runtime}))
        bot = Bot("100:unit-test")

        def incoming(chat_type: str, chat_id: int, actor: int, edited: bool = False) -> Update:
            chat = {"id": chat_id, "type": chat_type}
            sender = {"id": actor, "first_name": "User", "is_bot": False}
            data = {
                "message_id": 60, "date": 101, "chat": chat, "from": sender, "text": "Test reply",
                "message_thread_id": 30, "is_topic_message": True,
                "reply_to_message": {"message_id": 59, "date": 100, "chat": chat, "text": "Original"},
            }
            return Update.de_json({"update_id": 50, "edited_message" if edited else "message": data}, bot)

        await on_personal_message(incoming("supergroup", -1004, 1234), context)
        await on_personal_message(incoming("private", 1234, 1235), context)
        runtime.store.active_link.assert_not_awaited()
        with self.assertRaises(ApplicationHandlerStop):
            await on_personal_message(incoming("private", 1234, 1234), context)
        with self.assertRaises(ApplicationHandlerStop):
            await on_personal_message(incoming("private", 1234, 1234, edited=True), context)
        runtime.mirror.reply.assert_awaited_once()
        runtime.mirror.edit_reply.assert_awaited_once()
        runtime.mirror.owns_topic.assert_awaited_with(USER, 1234, 30)
        runtime.mirror.owns_topic.return_value = False
        await on_personal_message(incoming("private", 1234, 1234), context)
        runtime.mirror.reply.assert_awaited_once()
