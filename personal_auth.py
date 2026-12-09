from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Coroutine, TypeVar
from urllib.parse import urlencode

import httpx

from personal_store import PersonalLink, PersonalStore, _PendingLink, _Tokens

_STATE_TTL = 600
_CONFIRMATION_TTL = 300
_REFRESH_MARGIN = 30
_REQUEST_TIMEOUT = 10
_OAUTH_SERVERS = {"https://oauth.bitrix.info", "https://oauth.bitrix24.tech"}
_T = TypeVar("_T")


class PersonalAuthError(RuntimeError):
    """An authorization failure with a safe message and a stable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PendingPersonalLink:
    telegram_user_id: int
    bitrix_user_id: int
    name: str
    confirmation_token: str = field(repr=False)
    portal_url: str
    message_thread_id: int | None = None


class PersonalAuth:
    def __init__(
        self,
        store: PersonalStore,
        portal_url: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        *,
        client: httpx.AsyncClient | None = None,
        oauth_server: str = "https://oauth.bitrix.info",
    ) -> None:
        portal = _https_url(portal_url)
        if portal is None or portal.raw_path != b"/":
            raise ValueError("Personal mirror portal must be an HTTPS origin.")
        if _https_url(redirect_uri) is None:
            raise ValueError("Personal mirror callback must be an HTTPS URL.")
        if not client_id.strip() or not client_secret.strip():
            raise ValueError("Personal mirror OAuth client ID and secret are required.")
        server = oauth_server.rstrip("/")
        if server not in _OAUTH_SERVERS:
            raise ValueError("Personal mirror OAuth server is unsupported.")
        self.portal_url = str(portal).rstrip("/")
        self.redirect_uri = redirect_uri
        self._rest_endpoint = f"{self.portal_url}/rest/"
        self._token_endpoint = f"{server}/oauth/token/"
        self._client_id = client_id
        self._client_secret = client_secret
        self._store = store
        self._client = client if client is not None else httpx.AsyncClient(trust_env=False)
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def begin(self, telegram_user_id: int, *, message_thread_id: int | None = None) -> str:
        state = secrets.token_urlsafe(32)
        await self._store._begin(telegram_user_id, _digest(state), _STATE_TTL, message_thread_id)
        # Bitrix reads redirect_uri and scopes from the registered application.
        params = urlencode({"client_id": self._client_id, "state": state})
        return f"{self.portal_url}/oauth/authorize/?{params}"

    async def callback(self, state: str, code: str) -> PendingPersonalLink:
        if len(state) != 43:
            raise _invalid_state()
        state_digest = _digest(state)
        attempt = await self._store._consume_state(state_digest)
        if attempt is None:
            raise _invalid_state()
        telegram_user_id, message_thread_id = attempt
        if not code or len(code) > 1024:
            raise PersonalAuthError("authorization_rejected", "Bitrix24 did not provide a valid authorization code.")
        tokens, token_user_id = await self._exchange("authorization_code", code=code)
        profile = await self._post(f"{self._rest_endpoint}profile", json={"auth": tokens.access_token})
        identity = profile.get("result")
        bitrix_user_id = _positive_int(identity.get("ID")) if isinstance(identity, dict) else None
        if bitrix_user_id is None or (token_user_id is not None and token_user_id != bitrix_user_id):
            raise PersonalAuthError("invalid_profile", "Bitrix24 did not return the authorized user's profile.")
        name = " ".join(
            value.strip()
            for field_name in ("NAME", "LAST_NAME")
            if isinstance(value := identity.get(field_name), str) and value.strip()
        ) or f"Bitrix24 #{bitrix_user_id}"
        confirmation = secrets.token_urlsafe(24)
        pending = _PendingLink(telegram_user_id, bitrix_user_id, name, tokens)
        if not await self._store._save_confirmation(state_digest, _digest(confirmation), pending, _CONFIRMATION_TTL):
            raise _invalid_state()
        return PendingPersonalLink(telegram_user_id, bitrix_user_id, name, confirmation, self.portal_url, message_thread_id)

    async def confirm(self, telegram_user_id: int, confirmation_token: str) -> PersonalLink:
        if len(confirmation_token) != 32:
            raise _invalid_confirmation()
        return await _finish_write(self._confirm(telegram_user_id, _digest(confirmation_token)))

    async def _confirm(self, telegram_user_id: int, confirmation_digest: bytes) -> PersonalLink:
        async with self._store._write() as db:
            pending = self._store._consume_confirmation(db, telegram_user_id, confirmation_digest)
            if pending is None:
                failure = _invalid_confirmation()
            else:
                # Commit consumption even if Bitrix rejects the subscription.
                try:
                    if self._store._has_conflict(db, pending):
                        raise PersonalAuthError("link_conflict", "One of these accounts already has an active link.")
                    if pending.tokens.portal_url != self.portal_url:
                        raise _portal_mismatch()
                    result = await self._post(
                        f"{self._rest_endpoint}im.v2.Event.subscribe", json={"auth": pending.tokens.access_token}
                    )
                    if result.get("result") is not True:
                        raise PersonalAuthError("subscription_failed", "Bitrix24 did not enable the event subscription.")
                except PersonalAuthError as error:
                    failure = error
                else:
                    return self._store._activate(db, pending)
        raise failure

    async def get_access_token(self, link: PersonalLink) -> str:
        tokens = self._require_active(await self._store._active_tokens(link))
        if tokens.expires_at > time.time() + _REFRESH_MARGIN:
            return tokens.access_token
        return await _finish_write(self._refresh(link))

    async def _refresh(self, link: PersonalLink) -> str:
        async with self._store._write() as db:
            tokens = self._require_active(self._store._get_tokens(db, link))
            if tokens.expires_at > time.time() + _REFRESH_MARGIN:
                return tokens.access_token
            rotated, token_user_id = await self._exchange("refresh_token", refresh_token=tokens.refresh_token)
            if rotated.member_id != tokens.member_id or (token_user_id is not None and token_user_id != link.bitrix_user_id):
                raise _portal_mismatch()
            self._store._replace_tokens(db, link, rotated)
            return rotated.access_token

    def _require_active(self, tokens: _Tokens | None) -> _Tokens:
        if tokens is None:
            raise PersonalAuthError("inactive_link", "This personal mirror connection is inactive.")
        if tokens.portal_url != self.portal_url:
            raise _portal_mismatch()
        return tokens

    async def _exchange(self, grant_type: str, **credentials: str) -> tuple[_Tokens, int | None]:
        response = await self._post(
            self._token_endpoint,
            data={"grant_type": grant_type, "client_id": self._client_id, "client_secret": self._client_secret, **credentials},
        )
        endpoint = _https_url(response.get("client_endpoint"))
        if endpoint is None or str(endpoint) != self._rest_endpoint:
            raise _portal_mismatch()
        access = response.get("access_token")
        refresh = response.get("refresh_token")
        member_id = response.get("member_id")
        lifetime = _positive_int(response.get("expires_in"))
        token_user_id = _positive_int(response.get("user_id"))
        absolute_expiry = _positive_int(response.get("expires"))
        if (
            not all(isinstance(value, str) and value.strip() for value in (access, refresh, member_id))
            or lifetime is None
            or ("user_id" in response and token_user_id is None)
            or ("expires" in response and absolute_expiry is None)
        ):
            raise PersonalAuthError("invalid_token_response", "Bitrix24 did not return usable credentials.")
        now = time.time()
        expires_at = min(now + lifetime, absolute_expiry) if absolute_expiry is not None else now + lifetime
        if expires_at <= now:
            raise PersonalAuthError("invalid_token_response", "Bitrix24 did not return usable credentials.")
        return _Tokens(access, refresh, expires_at, member_id, self.portal_url), token_user_id

    async def _post(self, url: str, **body: Any) -> dict:
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                response = await self._client.post(url, follow_redirects=False, **body)
        except (httpx.RequestError, TimeoutError):
            raise PersonalAuthError("bitrix_unavailable", "Bitrix24 could not be reached. Try again shortly.") from None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code in {429, 503} or response.status_code >= 500:
            raise PersonalAuthError("bitrix_unavailable", "Bitrix24 could not complete the request. Try again shortly.")
        if not isinstance(payload, dict):
            raise PersonalAuthError("invalid_bitrix_response", "Bitrix24 returned an unexpected response.")
        if payload.get("error") == "invalid_client":
            raise PersonalAuthError("invalid_oauth_client", "Bitrix24 rejected the OAuth application credentials.")
        if payload.get("error") in ("invalid_grant", "expired_token", "invalid_token"):
            raise PersonalAuthError("reauthorization_required", "Bitrix24 authorization expired. Sign in again.")
        if not response.is_success or "error" in payload:
            raise PersonalAuthError("bitrix_rejected", "Bitrix24 rejected the request.")
        return payload


async def _finish_write(operation: Coroutine[Any, Any, _T]) -> _T:
    # The remote call can rotate credentials even if the caller stops waiting.
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        except Exception:
            pass
        raise


def _https_url(value: object) -> httpx.URL | None:
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        return None
    if not url.host or url.userinfo or "?" in value or "#" in value:
        return None
    return url


def _positive_int(value: object) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 20:
        value = int(value)
    if type(value) is int and 0 < value <= 2**63 - 1:
        return value
    return None


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _invalid_state() -> PersonalAuthError:
    return PersonalAuthError("invalid_state", "This Bitrix24 sign-in attempt is invalid or expired.")


def _invalid_confirmation() -> PersonalAuthError:
    return PersonalAuthError("invalid_confirmation", "This Bitrix24 connection confirmation is invalid or expired.")


def _portal_mismatch() -> PersonalAuthError:
    return PersonalAuthError("portal_mismatch", "Bitrix24 authorization does not match the configured portal or account.")
