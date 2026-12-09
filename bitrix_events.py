"""Durable imbot.v2 inbox. Event offsets are never message cursors."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from telegram.error import BadRequest, Forbidden, RetryAfter

logger = logging.getLogger(__name__)


async def persist_event_result(operation, *args, **kwargs):
    while True:
        try:
            return await operation(*args, **kwargs)
        except sqlite3.Error:
            logger.warning("Could not save event status to SQLite; will retry")
            await asyncio.sleep(2)

class EventContractError(RuntimeError):
    pass


def event_timestamp(value: str) -> int:
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            raise ValueError("timezone required")
        return int(date.timestamp())
    except (ValueError, TypeError, AttributeError) as exc:
        raise EventContractError("INVALID_EVENT_DATE") from exc


def event_dialog(data: dict) -> str:
    chat = data.get("chat") or {}
    if not isinstance(chat, dict):
        raise EventContractError("INVALID_EVENT_CHAT")
    dialog = chat.get("dialogId")
    if dialog is not None:
        if not isinstance(dialog, str) or not dialog:
            raise EventContractError("INVALID_EVENT_DIALOG")
        return dialog
    return "_bot"


class EventInbox:
    def __init__(self, path: str, portal_url: str, bot_id: int, *, dialog_id: str | None = None):
        self.path = Path(path).resolve()
        identity = f"{urlsplit(portal_url).netloc.lower()}:{bot_id}"
        self.scope = hashlib.sha256(identity.encode()).hexdigest()
        self.bot_id = bot_id
        self.dialog_id = dialog_id
        self._lock = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(f"{self.path}.{self.scope[:16]}.fetch.lock", "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError("Another fetch consumer owns this bot/database") from None
        self._lock = handle

    def release(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    async def _run(self, function):
        # A cancelled coroutine must not release the consumer lock while its DB
        # transaction is still running in a thread.
        task = asyncio.create_task(asyncio.to_thread(function))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        # An acknowledged event must survive a process/OS restart.
        connection.execute("PRAGMA synchronous=FULL")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    async def initialize(self) -> None:
        await self._run(self._initialize)

    def _initialize(self) -> None:
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bot_event_stream (
                    scope TEXT PRIMARY KEY, next_offset INTEGER NOT NULL DEFAULT 0,
                    started_at INTEGER NOT NULL, last_fetch_at INTEGER,
                    last_processed_at INTEGER, last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS bot_events (
                    scope TEXT NOT NULL, event_id INTEGER NOT NULL, dialog_id TEXT NOT NULL,
                    type TEXT NOT NULL, occurred_at INTEGER NOT NULL, data TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, last_error TEXT, updated_at INTEGER NOT NULL,
                    PRIMARY KEY (scope, event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_bot_events_ready
                    ON bot_events(scope, dialog_id, event_id, state);
            """)
            db.execute("INSERT OR IGNORE INTO bot_event_stream(scope, started_at) VALUES (?, ?)",
                       (self.scope, int(time.time())))
            db.execute("UPDATE bot_events SET state='uncertain', last_error='RESTART_DURING_SEND' "
                       "WHERE scope=? AND state='sending'", (self.scope,))
            db.execute("UPDATE bot_events SET state='pending' WHERE scope=? AND state='processing'",
                       (self.scope,))
            # A crash between persisting the message link and completing its event
            # is reconcilable locally. A missing link still requires human review.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_links'").fetchone():
                for row in db.execute("SELECT event_id,data FROM bot_events WHERE scope=? "
                                      "AND state='uncertain' AND type='ONIMBOTV2MESSAGEADD'", (self.scope,)).fetchall():
                    message_id = (json.loads(row["data"]).get("message") or {}).get("id")
                    link = db.execute("SELECT 1 FROM message_links WHERE bitrix_message_id=? AND origin='bitrix'",
                                      (message_id,)).fetchone()
                    if link:
                        db.execute("UPDATE bot_events SET state='done',data='{}',last_error=NULL "
                                   "WHERE scope=? AND event_id=?", (self.scope, row["event_id"]))

    async def position(self) -> tuple[int, int]:
        def read():
            with self._connect() as db:
                row = db.execute("SELECT next_offset, started_at FROM bot_event_stream WHERE scope=?",
                                 (self.scope,)).fetchone()
                return row[0], row[1]
        return await self._run(read)

    async def persist_page(self, page: dict, *, requested_offset: int) -> None:
        """Validate the whole response before advancing the durable acknowledgement."""
        events = page.get("events")
        next_offset = page.get("nextOffset")
        if (not isinstance(events, list) or type(next_offset) is not int
                or next_offset < requested_offset or not isinstance(page.get("hasMore"), bool)):
            raise EventContractError("INVALID_EVENT_PAGE")
        if not events and page["hasMore"]:
            raise EventContractError("EMPTY_PAGE_HAS_MORE")
        records = []
        last_id = requested_offset - 1
        for event in events:
            if not isinstance(event, dict):
                raise EventContractError("INVALID_EVENT")
            event_id = event.get("eventId")
            data = event.get("data")
            if (type(event_id) is not int or event_id <= last_id or event_id >= next_offset
                    or not isinstance(data, dict) or not isinstance(event.get("type"), str)):
                raise EventContractError("INVALID_EVENT_ORDER_OR_DATA")
            bot = data.get("bot") or {}
            if not isinstance(bot, dict) or bot.get("id") != self.bot_id:
                raise EventContractError("EVENT_BOT_MISMATCH")
            # Never persist auth/profile fields from the extended bot object.
            data = {k: v for k, v in data.items() if k in {
                "message", "chat", "user", "additionalMessages", "command", "reaction", "action"}}
            dialog_id = event_dialog(data)
            if self.dialog_id is None or dialog_id == self.dialog_id:
                records.append((event_id, dialog_id, event["type"],
                                event_timestamp(event.get("date")), json.dumps(data, ensure_ascii=False)))
            last_id = event_id
        if not events and next_offset != requested_offset:
            raise EventContractError("EMPTY_PAGE_ADVANCED_OFFSET")

        def persist():
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT next_offset FROM bot_event_stream WHERE scope=?",
                                     (self.scope,)).fetchone()[0]
                if current != requested_offset:
                    raise EventContractError("STALE_EVENT_OFFSET")
                now = int(time.time())
                db.executemany("INSERT OR IGNORE INTO bot_events "
                               "(scope,event_id,dialog_id,type,occurred_at,data,updated_at) "
                               "VALUES (?,?,?,?,?,?,?)", [(self.scope, *r, now) for r in records])
                db.execute("UPDATE bot_event_stream SET next_offset=?,last_fetch_at=?,last_error=NULL "
                           "WHERE scope=?", (next_offset, now, self.scope))
                # Completed payloads are scrubbed immediately; retain dedup IDs for a week.
                db.execute("DELETE FROM bot_events WHERE scope=? AND state='done' AND updated_at<? "
                           "AND event_id<?", (self.scope, now - 7 * 86400, requested_offset))
        await self._run(persist)

    async def claim(self) -> dict | None:
        def claim():
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("""
                    SELECT e.* FROM bot_events e WHERE e.scope=? AND e.state IN ('pending','retry')
                    AND e.retry_at<=? AND NOT EXISTS (
                        SELECT 1 FROM bot_events earlier WHERE earlier.scope=e.scope
                        AND earlier.dialog_id=e.dialog_id AND earlier.event_id<e.event_id
                        AND earlier.state!='done') ORDER BY e.event_id LIMIT 1
                """, (self.scope, time.time())).fetchone()
                if row is None:
                    return None
                db.execute("UPDATE bot_events SET state='processing', attempts=attempts+1 "
                           "WHERE scope=? AND event_id=?", (self.scope, row["event_id"]))
                event = dict(row)
                event["data"] = json.loads(event["data"])
                return event
        return await self._run(claim)

    async def mark_sending(self, event_id: int) -> None:
        await self.set_state(event_id, "sending")

    async def set_state(self, event_id: int, state: str, error: str | None = None, delay: float = 0) -> None:
        def update():
            with self._connect() as db:
                db.execute("UPDATE bot_events SET state=?,last_error=?,retry_at=?,updated_at=?,"
                           "data=CASE WHEN ?='done' THEN '{}' ELSE data END WHERE scope=? AND event_id=?",
                           (state, error, time.time() + delay, int(time.time()), state, self.scope, event_id))
                if state == "done":
                    db.execute("UPDATE bot_event_stream SET last_processed_at=? WHERE scope=?",
                               (int(time.time()), self.scope))
        await self._run(update)

    async def failed(self, event_id: int, error: str, delay: float) -> None:
        def fail():
            with self._connect() as db:
                # Never retry a send whose result may already exist remotely.
                db.execute("UPDATE bot_events SET state=CASE WHEN state='sending' THEN 'uncertain' "
                           "ELSE 'retry' END,last_error=?,retry_at=?,updated_at=? "
                           "WHERE scope=? AND event_id=?",
                           (error, time.time() + delay, int(time.time()), self.scope, event_id))
        await self._run(fail)

    async def fetch_error(self, code: str) -> None:
        def update():
            with self._connect() as db:
                db.execute("UPDATE bot_event_stream SET last_error=? WHERE scope=?", (code, self.scope))
        await self._run(update)

    async def status(self) -> dict:
        def read():
            with self._connect() as db:
                row = dict(db.execute("SELECT * FROM bot_event_stream WHERE scope=?", (self.scope,)).fetchone())
                row.pop("scope")
                row["states"] = dict(db.execute("SELECT state,COUNT(*) FROM bot_events WHERE scope=? GROUP BY state",
                                               (self.scope,)).fetchall())
                row["queue_size"] = sum(v for k, v in row["states"].items() if k != "done")
                row["errors"] = [dict(r) for r in db.execute(
                    "SELECT event_id,dialog_id,state,last_error FROM bot_events WHERE scope=? "
                    "AND last_error IS NOT NULL ORDER BY event_id LIMIT 20", (self.scope,))]
                return row
        return await self._run(read)


class EventRuntime:
    def __init__(self, settings, client, inbox: EventInbox, handler: Callable[[dict], Awaitable[None]]):
        self.settings, self.client, self.inbox, self.handler = settings, client, inbox, handler
        self.tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        self.inbox.acquire()
        try:
            await self.inbox.initialize()
            self.tasks = [asyncio.create_task(self._fetch(), name="bitrix-fetch")]
            self.tasks += [asyncio.create_task(self._worker(), name=f"bitrix-event-{i}")
                           for i in range(self.settings.bitrix_event_workers)]
        except BaseException:
            self.inbox.release()
            raise

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.inbox.release()

    async def fetch_once(self) -> bool:
        offset, _ = await self.inbox.position()
        status = await self.inbox.status()
        capacity = self.settings.bitrix_event_queue_limit - status["queue_size"]
        if capacity <= 0:
            await self.inbox.fetch_error("LOCAL_QUEUE_FULL")
            return False
        page = await self.client.get_events(offset=offset, limit=min(capacity, self.settings.bitrix_event_batch_size))
        # The next network request acknowledges only this committed page.
        await self.inbox.persist_page(page, requested_offset=offset)
        return page["hasMore"]

    async def _fetch(self) -> None:
        delay = self.settings.bitrix_event_poll_seconds
        while True:
            try:
                has_more = await self.fetch_once()
                delay = self.settings.bitrix_event_poll_seconds
                if has_more:
                    continue
            except Exception as exc:
                try:
                    await self.inbox.fetch_error(getattr(exc, "code", type(exc).__name__))
                except sqlite3.Error:
                    logger.warning("Could not save fetch status to SQLite")
                delay = min(max(delay * 2, 1), 60)
            await asyncio.sleep(delay)

    async def process_once(self) -> bool:
        event = await self.inbox.claim()
        if event is None:
            return False
        try:
            await self.handler(event)
        except EventContractError as exc:
            await persist_event_result(self.inbox.set_state, event["event_id"], "blocked", str(exc))
        except RetryAfter as exc:
            seconds = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else exc.retry_after
            await persist_event_result(self.inbox.set_state, event["event_id"], "retry", "RetryAfter", float(seconds))
        except (BadRequest, Forbidden) as exc:
            await persist_event_result(self.inbox.set_state, event["event_id"], "blocked", type(exc).__name__)
        except Exception as exc:
            delay = min(2 ** min(event["attempts"], 6), 60)
            code = getattr(exc, "code", type(exc).__name__)
            if getattr(exc, "delivery_rejected", False):
                await persist_event_result(self.inbox.set_state, event["event_id"], "retry", code, delay)
            else:
                await persist_event_result(self.inbox.failed, event["event_id"], code, delay)
        else:
            await persist_event_result(self.inbox.set_state, event["event_id"], "done")
        return True

    async def _worker(self) -> None:
        while True:
            try:
                await self.process_once()
            except sqlite3.Error:
                logger.warning("Could not claim event from SQLite; will retry")
                await asyncio.sleep(2)
            else:
                await asyncio.sleep(0.1)
