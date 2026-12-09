from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from dataclasses import astuple, dataclass, field
from pathlib import Path
from typing import AsyncIterator

from cryptography.fernet import Fernet, InvalidToken


class PersonalStoreError(RuntimeError):
    """The personal mirror state could not be read or written."""


@dataclass(frozen=True)
class PersonalLink:
    id: int
    telegram_user_id: int
    bitrix_user_id: int
    enabled_at: float
    name: str


@dataclass(frozen=True)
class _Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    member_id: str
    portal_url: str


@dataclass(frozen=True)
class _PendingLink:
    telegram_user_id: int
    bitrix_user_id: int
    name: str
    tokens: _Tokens


_LINK_FIELDS = "id, telegram_user_id, bitrix_user_id, enabled_at, name"


class PersonalStore:
    def __init__(self, path: str | Path, token_key: str | bytes) -> None:
        self._path = Path(path)
        try:
            self._cipher = Fernet(token_key)
        except (ValueError, TypeError):
            raise ValueError("Personal mirror token key must be a Fernet key.") from None

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect(timeout=15)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS personal_links (
                        id INTEGER PRIMARY KEY,
                        telegram_user_id INTEGER NOT NULL,
                        bitrix_user_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        enabled_at REAL,
                        tokens BLOB,
                        UNIQUE (telegram_user_id, bitrix_user_id),
                        CHECK ((enabled_at IS NULL) = (tokens IS NULL))
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS personal_active_telegram
                        ON personal_links (telegram_user_id) WHERE enabled_at IS NOT NULL;
                    CREATE UNIQUE INDEX IF NOT EXISTS personal_active_bitrix
                        ON personal_links (bitrix_user_id) WHERE enabled_at IS NOT NULL;
                    CREATE TABLE IF NOT EXISTS personal_login_attempts (
                        telegram_user_id INTEGER PRIMARY KEY,
                        state_digest BLOB NOT NULL UNIQUE,
                        expires_at REAL NOT NULL,
                        state_consumed INTEGER NOT NULL DEFAULT 0,
                        confirmation_digest BLOB,
                        bitrix_user_id INTEGER,
                        name TEXT,
                        tokens BLOB,
                        message_thread_id INTEGER
                    );
                """)
                columns = {row["name"] for row in db.execute("PRAGMA table_info(personal_login_attempts)")}
                if "message_thread_id" not in columns:
                    db.execute("ALTER TABLE personal_login_attempts ADD COLUMN message_thread_id INTEGER")
                db.execute("DELETE FROM personal_login_attempts WHERE expires_at <= ?", (time.time(),))
        except (OSError, sqlite3.Error):
            raise PersonalStoreError("Personal mirror storage could not be initialized.") from None

    def _connect(self, *, timeout: float = 0) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=timeout)
        db.row_factory = sqlite3.Row
        return db

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[sqlite3.Connection]:
        try:
            with closing(self._connect()) as db, db:
                # Wait without blocking the loop. Confirm and refresh keep this lock
                # through one bounded request so other processes cannot race them.
                deadline = time.monotonic() + 15
                while True:
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as error:
                        if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                            raise
                        await asyncio.sleep(0.025)
                yield db
        except sqlite3.Error:
            raise PersonalStoreError("Personal mirror storage is unavailable.") from None

    async def active_links(self) -> list[PersonalLink]:
        return await asyncio.to_thread(self._list_active, None)

    async def active_link(self, telegram_user_id: int) -> PersonalLink | None:
        links = await asyncio.to_thread(self._list_active, telegram_user_id)
        return links[0] if links else None

    def _list_active(self, telegram_user_id: int | None) -> list[PersonalLink]:
        query = f"SELECT {_LINK_FIELDS} FROM personal_links WHERE enabled_at IS NOT NULL"
        params = ()
        if telegram_user_id is not None:
            query += " AND telegram_user_id = ?"
            params = (telegram_user_id,)
        try:
            with closing(self._connect(timeout=5)) as db:
                return [PersonalLink(*row) for row in db.execute(query + " ORDER BY id", params)]
        except sqlite3.Error:
            raise PersonalStoreError("Personal mirror storage is unavailable.") from None

    async def disconnect(self, telegram_user_id: int) -> bool:
        async with self._write() as db:
            db.execute("DELETE FROM personal_login_attempts WHERE telegram_user_id = ?", (telegram_user_id,))
            changed = db.execute(
                "UPDATE personal_links SET enabled_at = NULL, tokens = NULL "
                "WHERE telegram_user_id = ? AND enabled_at IS NOT NULL",
                (telegram_user_id,),
            )
            return changed.rowcount > 0

    async def _begin(
        self, telegram_user_id: int, state_digest: bytes, ttl: float, message_thread_id: int | None,
    ) -> None:
        async with self._write() as db:
            now = time.time()
            db.execute("DELETE FROM personal_login_attempts WHERE expires_at <= ?", (now,))
            db.execute("DELETE FROM personal_login_attempts WHERE telegram_user_id = ?", (telegram_user_id,))
            db.execute(
                "INSERT INTO personal_login_attempts (telegram_user_id, state_digest, expires_at, message_thread_id) "
                "VALUES (?, ?, ?, ?)",
                (telegram_user_id, state_digest, now + ttl, message_thread_id),
            )

    async def _consume_state(self, state_digest: bytes) -> tuple[int, int | None] | None:
        async with self._write() as db:
            now = time.time()
            db.execute("DELETE FROM personal_login_attempts WHERE expires_at <= ?", (now,))
            row = db.execute(
                "SELECT telegram_user_id, message_thread_id FROM personal_login_attempts "
                "WHERE state_digest = ? AND state_consumed = 0",
                (state_digest,),
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE personal_login_attempts SET state_consumed = 1 WHERE state_digest = ?", (state_digest,))
            return row["telegram_user_id"], row["message_thread_id"]

    async def _save_confirmation(
        self, state_digest: bytes, confirmation_digest: bytes, pending: _PendingLink, ttl: float
    ) -> bool:
        async with self._write() as db:
            now = time.time()
            changed = db.execute(
                """
                UPDATE personal_login_attempts
                SET confirmation_digest = ?, bitrix_user_id = ?, name = ?, tokens = ?, expires_at = ?
                WHERE telegram_user_id = ? AND state_digest = ? AND expires_at > ?
                    AND state_consumed = 1 AND confirmation_digest IS NULL
                """,
                (
                    confirmation_digest, pending.bitrix_user_id, pending.name, self._encrypt(pending.tokens),
                    now + ttl, pending.telegram_user_id, state_digest, now,
                ),
            )
            return changed.rowcount == 1

    def _consume_confirmation(
        self, db: sqlite3.Connection, telegram_user_id: int, confirmation_digest: bytes
    ) -> _PendingLink | None:
        now = time.time()
        db.execute("DELETE FROM personal_login_attempts WHERE expires_at <= ?", (now,))
        row = db.execute(
            "SELECT bitrix_user_id, name, tokens FROM personal_login_attempts "
            "WHERE telegram_user_id = ? AND confirmation_digest = ?",
            (telegram_user_id, confirmation_digest),
        ).fetchone()
        if row is None:
            return None
        db.execute("DELETE FROM personal_login_attempts WHERE telegram_user_id = ?", (telegram_user_id,))
        return _PendingLink(telegram_user_id, row["bitrix_user_id"], row["name"], self._decrypt(row["tokens"]))

    def _has_conflict(self, db: sqlite3.Connection, pending: _PendingLink) -> bool:
        return db.execute(
            """
            SELECT 1 FROM personal_links WHERE enabled_at IS NOT NULL AND (
                (telegram_user_id = ? AND bitrix_user_id != ?) OR (bitrix_user_id = ? AND telegram_user_id != ?)
            )
            """,
            (pending.telegram_user_id, pending.bitrix_user_id, pending.bitrix_user_id, pending.telegram_user_id),
        ).fetchone() is not None

    def _activate(self, db: sqlite3.Connection, pending: _PendingLink) -> PersonalLink:
        db.execute(
            """
            INSERT INTO personal_links (telegram_user_id, bitrix_user_id, name, enabled_at, tokens)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (telegram_user_id, bitrix_user_id) DO UPDATE SET
                name = excluded.name,
                enabled_at = COALESCE(personal_links.enabled_at, excluded.enabled_at),
                tokens = excluded.tokens
            """,
            (pending.telegram_user_id, pending.bitrix_user_id, pending.name, time.time(), self._encrypt(pending.tokens)),
        )
        row = db.execute(
            f"SELECT {_LINK_FIELDS} FROM personal_links WHERE telegram_user_id = ? AND bitrix_user_id = ?",
            (pending.telegram_user_id, pending.bitrix_user_id),
        ).fetchone()
        return PersonalLink(*row)

    async def _active_tokens(self, link: PersonalLink) -> _Tokens | None:
        return await asyncio.to_thread(self._read_active_tokens, link)

    def _read_active_tokens(self, link: PersonalLink) -> _Tokens | None:
        try:
            with closing(self._connect(timeout=5)) as db:
                return self._get_tokens(db, link)
        except sqlite3.Error:
            raise PersonalStoreError("Personal mirror storage is unavailable.") from None

    def _get_tokens(self, db: sqlite3.Connection, link: PersonalLink) -> _Tokens | None:
        row = db.execute(
            "SELECT tokens FROM personal_links "
            "WHERE id = ? AND telegram_user_id = ? AND bitrix_user_id = ? AND enabled_at = ?",
            (link.id, link.telegram_user_id, link.bitrix_user_id, link.enabled_at),
        ).fetchone()
        return self._decrypt(row["tokens"]) if row else None

    def _replace_tokens(self, db: sqlite3.Connection, link: PersonalLink, tokens: _Tokens) -> None:
        db.execute("UPDATE personal_links SET tokens = ? WHERE id = ?", (self._encrypt(tokens), link.id))

    def _encrypt(self, tokens: _Tokens) -> bytes:
        return self._cipher.encrypt(json.dumps(astuple(tokens)).encode())

    def _decrypt(self, encrypted: bytes) -> _Tokens:
        try:
            return _Tokens(*json.loads(self._cipher.decrypt(encrypted)))
        except (InvalidToken, ValueError, TypeError):
            raise PersonalStoreError("Personal mirror credentials could not be decrypted.") from None
