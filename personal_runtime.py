"""Optional personal-mirror lifecycle and OAuth callback."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from fastapi.responses import PlainTextResponse
from telegram.error import RetryAfter

from bitrix_events import persist_event_result
from personal_events import PersonalInbox, UserEventClient

logger = logging.getLogger(__name__)
CALLBACK_PATH = "/bitrix/oauth/callback"
OAUTH_FIELDS = (
    "PERSONAL_BITRIX_PORTAL_URL",
    "PERSONAL_BITRIX_CLIENT_ID",
    "PERSONAL_BITRIX_CLIENT_SECRET",
    "PERSONAL_BITRIX_REDIRECT_URI",
    "PERSONAL_TOKEN_KEY",
)


class PersonalCallbackAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn includes the query string in the access-log request target.
        # Protect the reserved route even when the pilot is disabled.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            target = record.args[2]
            if isinstance(target, str) and target.startswith(CALLBACK_PATH):
                return False
        return True


@dataclass(frozen=True)
class PersonalSettings:
    portal_url: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    token_key: str = field(repr=False)
    db_path: str
    oauth_server: str = "https://oauth.bitrix.info"

    @classmethod
    def from_env(cls) -> PersonalSettings | None:
        values = {name: os.getenv(name, "").strip() for name in OAUTH_FIELDS}
        oauth_server = os.getenv("PERSONAL_BITRIX_OAUTH_SERVER", "").strip().rstrip("/")
        if not any(values.values()) and not oauth_server:
            return None
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise ValueError(f"Incomplete personal OAuth configuration. Missing {', '.join(missing)}")
        portal_url, client_id, client_secret, redirect_uri, token_key = values.values()
        _validate_https_url(OAUTH_FIELDS[0], portal_url, ("", "/"))
        _validate_https_url(OAUTH_FIELDS[3], redirect_uri, (CALLBACK_PATH,))
        db_path = os.getenv("PERSONAL_STATE_DB_PATH", "").strip() or "personal_mirror.sqlite3"
        if oauth_server and oauth_server not in {"https://oauth.bitrix.info", "https://oauth.bitrix24.tech"}:
            raise ValueError("PERSONAL_BITRIX_OAUTH_SERVER is unsupported")
        return cls(
            portal_url.rstrip("/"), client_id, client_secret, redirect_uri, token_key, db_path,
            oauth_server or "https://oauth.bitrix.info",
        )


def _validate_https_url(name: str, url: str, paths: tuple[str, ...]) -> None:
    try:
        parts = urlsplit(url)
        _ = parts.port
        valid = (
            parts.scheme == "https" and parts.hostname and parts.username is None
            and parts.path in paths and not any(char in url for char in "\\?#")
            and not any(char.isspace() or ord(char) < 32 for char in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be an HTTPS URL with path {paths[-1]} and no credentials, query, or fragment")


class PersonalRuntime:
    def __init__(self, config: PersonalSettings, settings, bot):
        from personal_auth import PersonalAuth
        from personal_mirror import PersonalMirror
        from personal_store import PersonalStore

        if Path(config.db_path).resolve() == Path(settings.mirror_state_db_path).resolve():
            raise ValueError("PERSONAL_STATE_DB_PATH must be separate from MIRROR_STATE_DB_PATH")
        self.config = config
        self.bot = bot
        self.store = PersonalStore(config.db_path, config.token_key)
        self.auth = PersonalAuth(
            self.store, config.portal_url, config.client_id, config.client_secret, config.redirect_uri,
            oauth_server=config.oauth_server,
        )
        self.client = httpx.AsyncClient(timeout=settings.request_timeout_seconds, trust_env=False)
        self.mirror = PersonalMirror(
            config.db_path, self.auth, bot,
            max_file_size_bytes=min(settings.max_file_size_bytes, 20 * 1024 * 1024),
            http=self.client,
        )
        self.inbox = PersonalInbox(config.db_path)
        self.events = UserEventClient(self.auth.portal_url, self.auth, self.client)
        self.locks = defaultdict(asyncio.Lock)
        self._workers: dict[tuple[int, float], asyncio.Task] = {}
        self._supervisor: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._poll_interval = max(1.0, settings.bitrix_event_poll_seconds)

    async def start(self) -> None:
        self.inbox.acquire()
        try:
            await self.inbox.initialize(self.auth.portal_url)
            await self.store.initialize()
            await self.mirror.initialize()
            self._supervisor = asyncio.create_task(self._supervise(), name="personal-events")
        except BaseException:
            self.inbox.release()
            raise

    async def stop(self) -> None:
        if self._supervisor is not None:
            self._supervisor.cancel()
            await asyncio.gather(self._supervisor, return_exceptions=True)
            self._supervisor = None
        for worker in self._workers.values():
            worker.cancel()
        await asyncio.gather(*self._workers.values(), return_exceptions=True)
        self._workers.clear()
        self.inbox.release()
        try:
            await self.client.aclose()
        finally:
            await self.auth.close()

    async def confirm(self, user_id: int, token: str):
        link = await self.auth.confirm(user_id, token)
        self._wake.set()
        return link

    async def disconnect(self, user_id: int) -> bool:
        link = await self.store.active_link(user_id)
        disconnected = await self.store.disconnect(user_id)
        if disconnected and link is not None:
            await self.inbox.clear_generation(link)
            self._wake.set()
        return disconnected

    async def _supervise(self) -> None:
        while True:
            self._wake.clear()
            delay = 2.0
            try:
                self._workers = {key: task for key, task in self._workers.items() if not task.done()}
                for link in await self.store.active_links():
                    key = (link.id, link.enabled_at)
                    if key not in self._workers:
                        self._workers[key] = asyncio.create_task(
                            self._consume(link), name="personal-account-events",
                        )
            except Exception:
                logger.warning("Could not read active personal Bitrix connections")
                delay = 10.0
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _consume(self, link) -> None:
        failures = 0
        opened = False
        while True:
            try:
                async with self.locks[link.telegram_user_id]:
                    active = await self.store.active_link(link.telegram_user_id)
                    if active is None or (active.id, active.enabled_at) != (link.id, link.enabled_at):
                        return
                    if not opened:
                        await self.inbox.open_generation(active)
                        opened = True
                    delay = await self._poll_once(active)
                failures = 0
            except Exception as exc:
                failures += 1
                delay = min(self._poll_interval * 2 ** min(failures, 6), 60)
                if isinstance(exc, httpx.HTTPStatusError):
                    retry_after = exc.response.headers.get("Retry-After", "")
                    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6:
                        delay = max(delay, int(retry_after))
                if failures == 1:
                    logger.warning("Personal Bitrix event polling failed")
            await asyncio.sleep(delay)

    async def _poll_once(self, link) -> float:
        event, attempts, wait = await self.inbox.claim(link)
        if event is not None:
            retry_after = None
            try:
                await self.mirror.handle_event(link, event)
            except sqlite3.OperationalError:
                retry_after = 2
            except RetryAfter as exc:
                if attempts < 5:
                    seconds = exc.retry_after
                    if hasattr(seconds, "total_seconds"):
                        seconds = seconds.total_seconds()
                    retry_after = max(1, float(seconds))
                else:
                    logger.warning("Personal event delivery exhausted Telegram rate-limit retries")
            except Exception as exc:
                if getattr(exc, "delivery_rejected", False) and attempts < 5:
                    retry_after = min(2 ** attempts, 60)
                else:
                    logger.warning("Personal event delivery ended without confirmation")
            await persist_event_result(self.inbox.finish, link, event["id"], retry_after=retry_after)
            return retry_after if retry_after is not None else 0
        if wait:
            return wait
        offset = await self.inbox.position(link)
        page = await self.events.get_page(link, offset)
        await self.inbox.persist_page(link, offset, page)
        return 0.1 if page["events"] else self._poll_interval

    async def oauth_callback(self, request: Request) -> PlainTextResponse:
        from personal_auth import PersonalAuthError
        from personal_handlers import confirmation_markup

        def page(message: str, status: int) -> PlainTextResponse:
            return PlainTextResponse(message, status_code=status, headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            })

        query = request.query_params
        states, codes = query.getlist("state"), query.getlist("code")
        if (
            "error" in query or len(states) != 1 or len(codes) != 1
            or not 1 <= len(states[0]) <= 256 or not 1 <= len(codes[0]) <= 4096
        ):
            return page("Не удалось войти. Начните вход заново в Telegram.", 400)
        try:
            pending = await self.auth.callback(states[0], codes[0])
            await self.bot.send_message(
                chat_id=pending.telegram_user_id,
                message_thread_id=pending.message_thread_id,
                text=f"Подтвердите подключение к {urlsplit(self.config.portal_url).netloc}.\n"
                     f"Аккаунт Битрикс24: {pending.name[:160]}",
                reply_markup=confirmation_markup(pending),
            )
        except PersonalAuthError as exc:
            logger.info("Personal Bitrix OAuth callback rejected: %s", exc.code)
            return page("Не удалось завершить вход. Начните вход заново в Telegram.", 400)
        except Exception as exc:
            logger.info("Personal Bitrix OAuth callback did not complete: %s", type(exc).__name__)
            return page("Не удалось завершить вход. Начните вход заново в Telegram.", 400)
        return page("Вернитесь в Telegram и подтвердите подключение.", 200)
