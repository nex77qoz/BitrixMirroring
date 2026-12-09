"""Durable inbox for the Bitrix24 user event stream."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import httpx

from bitrix_events import EventContractError


class UserEventClient:
    def __init__(self, portal_url, auth, client: httpx.AsyncClient):
        self.url = f"{portal_url}/rest/im.v2.Event.get"
        self.auth = auth
        self.client = client

    async def get_page(self, link, offset: int) -> dict:
        token = await self.auth.get_access_token(link)
        response = await self.client.post(self.url, json={"auth": token, "offset": offset, "limit": 50})
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("error") or not isinstance(body.get("result"), dict):
            raise EventContractError("INVALID_PERSONAL_EVENT_RESULT")
        return body["result"]


class PersonalInbox:
    def __init__(self, path: str):
        self.path = Path(path).resolve()
        self._lock = None

    def acquire(self) -> None:
        if self._lock is not None:
            raise RuntimeError("Personal event consumer is already running")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(f"{self.path}.personal-fetch.lock", "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise RuntimeError("Another process owns the personal event inbox") from None
        except BaseException:
            handle.close()
            raise
        self._lock = handle

    def release(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    @staticmethod
    async def _run(function, *args):
        # Cancellation must wait for the transaction before releasing the file lock.
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    async def initialize(self, portal_url: str) -> None:
        await self._run(self._initialize, portal_url)

    def _initialize(self, portal_url: str) -> None:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS personal_database_origin (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    portal_url TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_event_position (
                    link_id INTEGER PRIMARY KEY,
                    generation REAL NOT NULL,
                    next_offset INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_event_inbox (
                    link_id INTEGER NOT NULL,
                    generation REAL NOT NULL,
                    event_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    claimed INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    ready_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (link_id, generation, event_id)
                );
            """)
            db.execute("INSERT OR IGNORE INTO personal_database_origin VALUES (1, ?)", (portal_url,))
            origin = db.execute("SELECT portal_url FROM personal_database_origin WHERE id=1").fetchone()[0]
            if origin != portal_url:
                raise ValueError("Personal state database belongs to another Bitrix24 portal")
            # The transport uses durable send attempts to distinguish replay from
            # an unknown outcome. A claim alone only reserves an event for work.
            db.execute("UPDATE personal_event_inbox SET claimed=0 WHERE claimed=1")

    async def open_generation(self, link) -> None:
        await self._run(self._open_generation, link.id, link.enabled_at)

    def _open_generation(self, link_id: int, generation: float) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO personal_event_position VALUES (?, ?, 0) "
                "ON CONFLICT(link_id) DO UPDATE SET generation=excluded.generation, next_offset=0 "
                "WHERE generation != excluded.generation",
                (link_id, generation),
            )
            db.execute(
                "DELETE FROM personal_event_inbox WHERE link_id=? AND generation!=?",
                (link_id, generation),
            )

    async def clear_generation(self, link) -> None:
        await self._run(self._clear_generation, link.id, link.enabled_at)

    def _clear_generation(self, link_id: int, generation: float) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM personal_event_inbox WHERE link_id=? AND generation=?", (link_id, generation))
            db.execute("DELETE FROM personal_event_position WHERE link_id=? AND generation=?", (link_id, generation))

    async def position(self, link) -> int:
        return await self._run(self._position, link.id, link.enabled_at)

    def _position(self, link_id: int, generation: float) -> int:
        with self._connect() as db:
            row = db.execute(
                "SELECT next_offset FROM personal_event_position WHERE link_id=? AND generation=?",
                (link_id, generation),
            ).fetchone()
            if row is None:
                raise EventContractError("PERSONAL_EVENT_GENERATION_CHANGED")
            return row[0]

    async def persist_page(self, link, offset: int, page: dict) -> None:
        rows, next_offset = [], page.get("nextOffset")
        events = page.get("events")
        if type(next_offset) is not int or not offset <= next_offset <= 2**63 - 1:
            raise EventContractError("INVALID_PERSONAL_EVENT_OFFSET")
        if not isinstance(events, list) or type(page.get("hasMore")) is not bool:
            raise EventContractError("INVALID_PERSONAL_EVENT_PAGE")
        if not events and (next_offset != offset or page["hasMore"]):
            raise EventContractError("INVALID_EMPTY_PERSONAL_EVENT_PAGE")

        last_id = max(0, offset - 1)
        for event in events:
            if not isinstance(event, dict):
                raise EventContractError("INVALID_PERSONAL_EVENT")
            event_id = event.get("eventId")
            kind, date, data = event.get("type"), event.get("date"), event.get("data")
            if (
                type(event_id) is not int or not last_id < event_id < next_offset
                or not isinstance(kind, str) or not kind
                or not isinstance(date, str) or not isinstance(data, dict)
            ):
                raise EventContractError("INVALID_PERSONAL_EVENT")
            last_id = event_id
            try:
                timestamp = datetime.fromisoformat(date.replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    raise ValueError
            except ValueError:
                raise EventContractError("INVALID_PERSONAL_EVENT_DATE") from None
            # A second-resolution event in the activation second might have
            # occurred while disconnected. Skip that ambiguous interval.
            if timestamp.timestamp() < link.enabled_at:
                continue
            payload = json.dumps({"id": event_id, "type": kind, "date": date, "data": data})
            rows.append((link.id, link.enabled_at, event_id, payload))

        await self._run(self._persist_page, link.id, link.enabled_at, offset, next_offset, rows)

    def _persist_page(self, link_id: int, generation: float, offset: int, next_offset: int, rows: list) -> None:
        with self._connect() as db:
            updated = db.execute(
                "UPDATE personal_event_position SET next_offset=? WHERE link_id=? AND generation=? AND next_offset=?",
                (next_offset, link_id, generation, offset),
            )
            if updated.rowcount != 1:
                raise EventContractError("PERSONAL_EVENT_CURSOR_CHANGED")
            db.executemany(
                "INSERT INTO personal_event_inbox (link_id, generation, event_id, payload) VALUES (?, ?, ?, ?)",
                rows,
            )

    async def claim(self, link) -> tuple[dict | None, int, float]:
        return await self._run(self._claim, link.id, link.enabled_at)

    def _claim(self, link_id: int, generation: float) -> tuple[dict | None, int, float]:
        with self._connect() as db:
            row = db.execute(
                "SELECT event_id, payload, attempts, ready_at FROM personal_event_inbox "
                "WHERE link_id=? AND generation=? AND claimed=0 ORDER BY event_id LIMIT 1",
                (link_id, generation),
            ).fetchone()
            if row is None:
                return None, 0, 0
            event_id, payload, attempts, ready_at = row
            remaining = ready_at - time.time()
            if remaining > 0:
                return None, 0, remaining
            db.execute(
                "UPDATE personal_event_inbox SET claimed=1, attempts=attempts+1 "
                "WHERE link_id=? AND generation=? AND event_id=?",
                (link_id, generation, event_id),
            )
            return json.loads(payload), attempts + 1, 0

    async def finish(self, link, event_id: int, *, retry_after: float | None = None) -> None:
        await self._run(self._finish, link.id, link.enabled_at, event_id, retry_after)

    def _finish(self, link_id: int, generation: float, event_id: int, retry_after: float | None) -> None:
        with self._connect() as db:
            key = (link_id, generation, event_id)
            if retry_after is None:
                db.execute("DELETE FROM personal_event_inbox WHERE link_id=? AND generation=? AND event_id=?", key)
            else:
                db.execute(
                    "UPDATE personal_event_inbox SET claimed=0, ready_at=? "
                    "WHERE link_id=? AND generation=? AND event_id=?",
                    (time.time() + retry_after, *key),
                )
