from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet

from personal_auth import PendingPersonalLink, PersonalAuth, PersonalAuthError
from personal_store import PersonalLink, PersonalStore, PersonalStoreError

_PORTAL = "https://example.bitrix24.com"
_TOKEN_ENDPOINT = "https://oauth.bitrix.info/oauth/token/"
_CLIENT_ID = "local.test"
_CLIENT_SECRET = "client-secret-for-tests"
_CALLBACK = "https://mirror.example.com/personal/oauth/callback"


def _pair(bitrix_user_id: int, *, lifetime: int = 3600, label: str = "original") -> dict:
    return {
        "access_token": f"{label}-access-{bitrix_user_id}",
        "refresh_token": f"{label}-refresh-{bitrix_user_id}",
        "client_endpoint": f"{_PORTAL}/rest/",
        "server_endpoint": "https://ignore.example/rest/",
        "domain": "oauth.bitrix.info",
        "member_id": "example-portal-member-id",
        "user_id": bitrix_user_id,
        "expires_in": lifetime,
    }


class PersonalAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / "personal.sqlite3"
        self.key = Fernet.generate_key()
        self.store = PersonalStore(self.db_path, self.key)
        await self.store.initialize()
        self.exchanges = []
        self.profiles = []
        self.subscriptions = []
        self.refreshes = []
        self.subscribed = asyncio.Event()
        self.refresh_started = asyncio.Event()
        self.allow_subscription = asyncio.Event()
        self.allow_refresh = asyncio.Event()
        self.allow_subscription.set()
        self.allow_refresh.set()
        self.subscription_payload = {"result": True}
        self.exchange_lifetime = 3600
        self.exchange_changes = {}
        self.refresh_changes = {}
        self.profile_id = None
        self.refresh_status = 200
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._mock_bitrix), follow_redirects=True)
        self.addAsyncCleanup(self.client.aclose)
        self.auth = self._make_auth(self.store)
        self.addAsyncCleanup(self.auth.close)

    def _make_auth(self, store: PersonalStore) -> PersonalAuth:
        return PersonalAuth(store, _PORTAL, _CLIENT_ID, _CLIENT_SECRET, _CALLBACK, client=self.client)

    async def _mock_bitrix(self, request: httpx.Request) -> httpx.Response:
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.query, b"")
        if str(request.url) == _TOKEN_ENDPOINT:
            data = parse_qs(request.content.decode())
            self.assertEqual(data.pop("client_id"), [_CLIENT_ID])
            self.assertEqual(data.pop("client_secret"), [_CLIENT_SECRET])
            if data.pop("grant_type") == ["authorization_code"]:
                code = data["code"][0]
                self.exchanges.append(code)
                pair = _pair(int(code), lifetime=self.exchange_lifetime)
                return httpx.Response(200, json=pair | self.exchange_changes)
            refresh_token = data["refresh_token"][0]
            self.refreshes.append(refresh_token)
            self.refresh_started.set()
            await self.allow_refresh.wait()
            pair = _pair(int(refresh_token.rsplit("-", 1)[1]), label="rotated")
            return httpx.Response(self.refresh_status, json=pair | self.refresh_changes)
        auth = json.loads(request.content)["auth"]
        user_id = int(auth.rsplit("-", 1)[1])
        if str(request.url) == f"{_PORTAL}/rest/profile":
            self.profiles.append(user_id)
            return httpx.Response(200, json={"result": {"ID": self.profile_id or str(user_id), "NAME": "Ada", "LAST_NAME": "Lovelace"}})
        self.assertEqual(str(request.url), f"{_PORTAL}/rest/im.v2.Event.subscribe")
        self.subscriptions.append(user_id)
        self.subscribed.set()
        await self.allow_subscription.wait()
        return httpx.Response(200, json=self.subscription_payload)

    async def _begin(self, telegram_user_id: int) -> str:
        url = urlsplit(await self.auth.begin(telegram_user_id))
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", f"{_PORTAL}/oauth/authorize/")
        query = parse_qs(url.query)
        self.assertEqual(set(query), {"client_id", "state"})
        self.assertEqual(query["client_id"], [_CLIENT_ID])
        return query["state"][0]

    async def _pending(self, telegram_user_id: int, bitrix_user_id: int) -> PendingPersonalLink:
        return await self.auth.callback(await self._begin(telegram_user_id), str(bitrix_user_id))

    async def _connect(self, telegram_user_id: int, bitrix_user_id: int) -> PersonalLink:
        pending = await self._pending(telegram_user_id, bitrix_user_id)
        return await self.auth.confirm(telegram_user_id, pending.confirmation_token)

    async def test_confirmation_is_bound_to_telegram_account_and_only_activates_after_subscription(self) -> None:
        state = await self._begin(301)
        pending = await self.auth.callback(state, "42")
        self.assertEqual((pending.telegram_user_id, pending.bitrix_user_id, pending.name, pending.portal_url),
                         (301, 42, "Ada Lovelace", _PORTAL))
        self.assertNotIn(pending.confirmation_token, repr(pending))
        self.assertEqual(await self.store.active_links(), [])
        self.assertEqual(self.subscriptions, [])
        with self.assertRaises(PersonalAuthError) as repeated_state:
            await self.auth.callback(state, "42")
        self.assertEqual(repeated_state.exception.code, "invalid_state")
        with self.assertRaises(PersonalAuthError) as other_account:
            await self.auth.confirm(302, pending.confirmation_token)
        self.assertEqual(other_account.exception.code, "invalid_confirmation")
        self.allow_subscription.clear()
        confirmation = asyncio.create_task(self.auth.confirm(301, pending.confirmation_token))
        await asyncio.wait_for(self.subscribed.wait(), timeout=1)
        try:
            self.assertEqual(await self.store.active_links(), [])
        finally:
            self.allow_subscription.set()
            link = await confirmation
        self.assertEqual(await self.store.active_link(301), link)
        self.assertEqual(await self.auth.get_access_token(link), "original-access-42")
        with self.assertRaises(PersonalAuthError) as repeated_confirmation:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(repeated_confirmation.exception.code, "invalid_confirmation")
        self.assertEqual(self.subscriptions, [42])

    async def test_attempts_expire_and_starting_again_invalidates_earlier_attempt(self) -> None:
        old_state = await self._begin(301)
        with patch("personal_auth._STATE_TTL", -1):
            expired_state = await self._begin(301)
        for state in (old_state, expired_state):
            with self.assertRaises(PersonalAuthError) as rejected:
                await self.auth.callback(state, "42")
            self.assertEqual(rejected.exception.code, "invalid_state")
        self.assertEqual(self.exchanges, [])
        with patch("personal_auth._CONFIRMATION_TTL", -1):
            pending = await self._pending(301, 42)
        with self.assertRaises(PersonalAuthError) as expired_confirmation:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(expired_confirmation.exception.code, "invalid_confirmation")
        pending = await self._pending(301, 42)
        await self._begin(301)
        with self.assertRaises(PersonalAuthError) as superseded_confirmation:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(superseded_confirmation.exception.code, "invalid_confirmation")
        self.assertEqual(self.subscriptions, [])

    async def test_disconnect_also_invalidates_pending_authorization(self) -> None:
        pending = await self._pending(301, 42)
        self.assertFalse(await self.store.disconnect(301))
        with self.assertRaises(PersonalAuthError) as rejected:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(rejected.exception.code, "invalid_confirmation")

    async def test_portal_mismatch_is_rejected_before_profile_request(self) -> None:
        self.exchange_changes = {"client_endpoint": f"{_PORTAL}.other.example/rest/"}
        with self.assertRaises(PersonalAuthError) as rejected:
            await self._pending(301, 42)
        self.assertEqual(rejected.exception.code, "portal_mismatch")
        self.assertEqual(self.profiles, [])

    async def test_oauth_user_id_must_match_profile(self) -> None:
        self.profile_id = "43"
        with self.assertRaises(PersonalAuthError) as rejected:
            await self._pending(301, 42)
        self.assertEqual(rejected.exception.code, "invalid_profile")
        self.assertEqual(await self.store.active_links(), [])

    async def test_portal_redirect_is_never_followed(self) -> None:
        urls = []

        def redirect(request: httpx.Request) -> httpx.Response:
            urls.append(str(request.url))
            return httpx.Response(307, headers={"Location": "https://other.example/token"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect), follow_redirects=True) as client:
            auth = PersonalAuth(self.store, _PORTAL, _CLIENT_ID, _CLIENT_SECRET, _CALLBACK, client=client)
            state = await self._begin(301)
            with self.assertRaises(PersonalAuthError):
                await auth.callback(state, "42")
        self.assertEqual(urls, [_TOKEN_ENDPOINT])

    async def test_account_conflicts_apply_before_subscription_across_store_instances(self) -> None:
        state = await self._begin(301)
        original = await self.auth.callback(state, "42")
        contender = await self._pending(302, 42)
        second_auth = self._make_auth(PersonalStore(self.db_path, self.key))
        self.allow_subscription.clear()
        first = asyncio.create_task(self.auth.confirm(301, original.confirmation_token))
        await asyncio.wait_for(self.subscribed.wait(), timeout=1)
        second = asyncio.create_task(second_auth.confirm(302, contender.confirmation_token))
        self.allow_subscription.set()
        link = await first
        with self.assertRaises(PersonalAuthError) as same_bitrix:
            await second
        self.assertEqual(same_bitrix.exception.code, "link_conflict")
        other_bitrix = await self._pending(301, 43)
        with self.assertRaises(PersonalAuthError) as same_telegram:
            await second_auth.confirm(301, other_bitrix.confirmation_token)
        self.assertEqual(same_telegram.exception.code, "link_conflict")
        self.assertEqual(self.subscriptions, [42])
        self.assertEqual(await self.store.active_links(), [link])

    async def test_failed_subscription_consumes_confirmation_and_leaves_link_inactive(self) -> None:
        pending = await self._pending(301, 42)
        self.subscription_payload = {"result": False}
        with self.assertRaises(PersonalAuthError) as rejected:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(rejected.exception.code, "subscription_failed")
        self.assertEqual(await self.store.active_links(), [])
        self.subscription_payload = {"result": True}
        with self.assertRaises(PersonalAuthError) as repeated:
            await self.auth.confirm(301, pending.confirmation_token)
        self.assertEqual(repeated.exception.code, "invalid_confirmation")
        self.assertEqual(self.subscriptions, [42])

    async def test_disconnect_erases_tokens_and_preserves_pair_id_and_attached_routes(self) -> None:
        original = await self._connect(301, 42)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TABLE test_routes (link_id INTEGER, topic_id INTEGER)")
            db.execute("INSERT INTO test_routes VALUES (?, ?)", (original.id, 1001))
        self.assertTrue(await self.store.disconnect(301))
        self.assertFalse(await self.store.disconnect(301))
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT tokens FROM personal_links WHERE id = ?", (original.id,)).fetchone(),
                             (None,))
        replacement = await self._connect(301, 43)
        self.assertNotEqual(original.id, replacement.id)
        self.assertTrue(await self.store.disconnect(301))
        restored = await self._connect(301, 42)
        self.assertEqual(original.id, restored.id)
        self.assertGreater(restored.enabled_at, original.enabled_at)
        with self.assertRaises(PersonalAuthError) as stale_link:
            await self.auth.get_access_token(original)
        self.assertEqual(stale_link.exception.code, "inactive_link")
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT topic_id FROM test_routes WHERE link_id = ?", (restored.id,)).fetchone(),
                             (1001,))

    async def test_reauthorization_of_same_active_pair_keeps_delivery_cutoff(self) -> None:
        original = await self._connect(301, 42)
        self.exchange_changes = _pair(42, label="new-login")
        reauthorized = await self._connect(301, 42)
        self.assertEqual(original, reauthorized)
        self.assertEqual(await self.auth.get_access_token(original), "new-login-access-42")

    async def test_pending_and_active_pairs_are_encrypted_and_persist_across_restart(self) -> None:
        pending = await self._pending(301, 42)
        with closing(sqlite3.connect(self.db_path)) as db:
            dump = "\n".join(db.iterdump())
            encoded = db.execute("SELECT tokens FROM personal_login_attempts").fetchone()[0]
        for secret in ("original-access-42", "original-refresh-42", pending.confirmation_token):
            self.assertNotIn(secret, dump)
        self.assertIn(b"original-refresh-42", Fernet(self.key).decrypt(encoded))
        restarted = PersonalStore(self.db_path, self.key)
        await restarted.initialize()
        auth = self._make_auth(restarted)
        link = await auth.confirm(301, pending.confirmation_token)
        with closing(sqlite3.connect(self.db_path)) as db:
            encoded = db.execute("SELECT tokens FROM personal_links").fetchone()[0]
        self.assertIn(b"original-access-42", Fernet(self.key).decrypt(encoded))
        wrong_key = self._make_auth(PersonalStore(self.db_path, Fernet.generate_key()))
        with self.assertRaises(PersonalStoreError):
            await wrong_key.get_access_token(link)

    async def test_refresh_rotates_once_across_clients_and_cancellation_does_not_lose_new_pair(self) -> None:
        self.exchange_lifetime = 5
        link = await self._connect(301, 42)
        second_auth = self._make_auth(PersonalStore(self.db_path, self.key))
        self.allow_refresh.clear()
        first = asyncio.create_task(self.auth.get_access_token(link))
        await asyncio.wait_for(self.refresh_started.wait(), timeout=1)
        second = asyncio.create_task(second_auth.get_access_token(link))
        first.cancel()
        self.allow_refresh.set()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(await second, "rotated-access-42")
        self.assertEqual(self.refreshes, ["original-refresh-42"])
        with closing(sqlite3.connect(self.db_path)) as db:
            encoded = db.execute("SELECT tokens FROM personal_links").fetchone()[0]
        self.assertIn(b"rotated-refresh-42", Fernet(self.key).decrypt(encoded))

    async def test_refresh_failure_is_safe_and_does_not_replace_existing_pair(self) -> None:
        self.exchange_lifetime = 5
        link = await self._connect(301, 42)
        self.refresh_status = 400
        self.refresh_changes = {"error": "invalid_grant", "error_description": "original-refresh-42"}
        with self.assertRaises(PersonalAuthError) as rejected:
            await self.auth.get_access_token(link)
        self.assertEqual(rejected.exception.code, "reauthorization_required")
        self.assertNotIn("original-refresh-42", str(rejected.exception))
        self.refresh_status = 200
        self.refresh_changes = {"member_id": "unexpected-member"}
        with self.assertRaises(PersonalAuthError) as mismatch:
            await self.auth.get_access_token(link)
        self.assertEqual(mismatch.exception.code, "portal_mismatch")
        self.refresh_changes = {}
        self.assertEqual(await self.auth.get_access_token(link), "rotated-access-42")
        self.assertEqual(self.refreshes, ["original-refresh-42"] * 3)

    async def test_disconnect_during_refresh_leaves_no_active_credentials(self) -> None:
        self.exchange_lifetime = 5
        link = await self._connect(301, 42)
        self.allow_refresh.clear()
        refresh = asyncio.create_task(self.auth.get_access_token(link))
        await asyncio.wait_for(self.refresh_started.wait(), timeout=1)
        other_store = PersonalStore(self.db_path, self.key)
        disconnect = asyncio.create_task(other_store.disconnect(301))
        self.allow_refresh.set()
        self.assertEqual(await refresh, "rotated-access-42")
        self.assertTrue(await disconnect)
        self.assertIsNone(await self.store.active_link(301))
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT tokens FROM personal_links").fetchone(), (None,))
        with self.assertRaises(PersonalAuthError) as inactive_link:
            await self.auth.get_access_token(link)
        self.assertEqual(inactive_link.exception.code, "inactive_link")
