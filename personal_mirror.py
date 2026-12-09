"""Private Telegram topics backed by each employee's Bitrix user connection."""
from __future__ import annotations

import asyncio
import hashlib
import html
import math
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

import httpx
from telegram import Message, ReplyParameters
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from mirror_service import _bbcode_to_html
from personal_bitrix import PersonalBitrix, PersonalBitrixError

_GROUP_DIALOG = re.compile(r"chat[1-9][0-9]*")
_PRIVATE_DIALOG = re.compile(r"[1-9][0-9]*")
_ADD = "ONIMV2MESSAGEADD"
_UPDATE = "ONIMV2MESSAGEUPDATE"
_MAX_CAPTION = 1024
_MAX_TEXT = 4096
_UPLOAD_EXTENSIONS = {"photo": ".jpg", "document": ".bin", "video": ".mp4", "audio": ".mp3"}
_UNSUPPORTED_MEDIA = {"animation": "анимация", "voice": "голосовое сообщение",
                      "video_note": "видеосообщение", "sticker": "стикер"}


class PersonalMirrorError(RuntimeError):
    def __init__(self, code: str, *, permanent: bool = False, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.permanent = permanent
        self.uncertain = uncertain
        self.delivery_rejected = not (permanent or uncertain)


def _timestamp(value: str | float) -> float:
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
        date = datetime.fromisoformat(value)
        if date.tzinfo is None:
            raise ValueError
        return date.timestamp()
    except (TypeError, ValueError, OverflowError):
        raise PersonalMirrorError("INVALID_PERSONAL_EVENT_DATE", permanent=True) from None


def _positive_id(value) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        value = int(value)
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _telegram_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _render(author: str, text: str, limit: int, suffix: str = "", *, plain: bool = False) -> str:
    author = author[:128]
    prefix = f"Отправитель: <b>{html.escape(author)}</b>"
    if suffix:
        text = f"{text}\n\n{suffix}".strip()
    if not text:
        return prefix
    budget = limit - _telegram_length(f"Отправитель: {author}\n\n")
    if _telegram_length(text) > budget:
        text = text.encode("utf-16-le")[: (budget - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
        return f"{prefix}\n\n{html.escape(text)}"
    return f"{prefix}\n\n{html.escape(text) if plain else _bbcode_to_html(text)}"


def _missing_topic(error: BadRequest) -> bool:
    return str(error).casefold() in {"message thread not found", "message_thread_not_found"}


async def _with_body(method, field, author, text, limit, notice="", **options):
    try:
        return await method(**options, **{field: _render(author, text, limit, notice)})
    except BadRequest as exc:
        if not str(exc).casefold().startswith("can't parse entities"):
            raise
        # Bitrix BBCode can include nesting that Telegram HTML rejects.
    return await method(**options, **{field: _render(author, text, limit, notice, plain=True)})


class PersonalMirror:
    def __init__(self, path, auth, bot, *, max_file_size_bytes=20 * 1024 * 1024, http: httpx.AsyncClient | None = None):
        self.path = Path(path)
        self.bot = bot
        self.bitrix = PersonalBitrix(auth, http)
        self.max_file_size_bytes = max_file_size_bytes
        self._locks = defaultdict(asyncio.Lock)

    async def _db(self, sql, args=(), *, one=False):
        def execute():
            with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                cursor = db.execute(sql, args)
                if cursor.description:
                    return cursor.fetchone() if one else cursor.fetchall()
                return cursor.rowcount

        # Keep the transaction inside the link lock even when a caller is cancelled.
        task = asyncio.create_task(asyncio.to_thread(execute))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def initialize(self) -> None:
        portal = self.bitrix.portal_url

        def initialize():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(mode=0o600)
            with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS personal_database_origin (
                        id INTEGER PRIMARY KEY CHECK (id=1), portal_url TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS personal_mirror_topics (
                        link_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, dialog_id TEXT NOT NULL,
                        thread_id INTEGER, creation_event_id INTEGER NOT NULL,
                        PRIMARY KEY (link_id, chat_id, dialog_id),
                        UNIQUE (link_id, chat_id, thread_id)
                    );
                    CREATE TABLE IF NOT EXISTS personal_mirror_groups (
                        link_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, dialog_id TEXT NOT NULL,
                        enabled_at REAL NOT NULL, name TEXT NOT NULL,
                        PRIMARY KEY (link_id, chat_id, dialog_id)
                    );
                    CREATE TABLE IF NOT EXISTS personal_mirror_incoming (
                        link_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, dialog_id TEXT NOT NULL,
                        bitrix_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
                        thread_id INTEGER NOT NULL, telegram_id INTEGER, kind TEXT,
                        author TEXT NOT NULL, has_text INTEGER NOT NULL, notice TEXT NOT NULL DEFAULT '',
                        last_edit_at REAL NOT NULL DEFAULT 0, last_edit_id INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (link_id, chat_id, dialog_id, bitrix_id, file_id),
                        UNIQUE (link_id, chat_id, thread_id, telegram_id)
                    );
                    CREATE TABLE IF NOT EXISTS personal_mirror_outgoing (
                        link_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL,
                        telegram_id INTEGER NOT NULL, dialog_id TEXT NOT NULL, bitrix_id INTEGER,
                        revision TEXT, edit_at REAL NOT NULL DEFAULT 0,
                        edit_state TEXT NOT NULL DEFAULT 'done',
                        PRIMARY KEY (link_id, chat_id, thread_id, telegram_id),
                        UNIQUE (link_id, chat_id, dialog_id, bitrix_id)
                    );
                """)
                db.execute("INSERT OR IGNORE INTO personal_database_origin VALUES (1, ?)", (portal,))
                stored_portal = db.execute("SELECT portal_url FROM personal_database_origin WHERE id=1").fetchone()[0]
                if stored_portal != portal:
                    raise PersonalMirrorError("PERSONAL_MIRROR_PORTAL_CHANGED", permanent=True)

        await asyncio.to_thread(initialize)

    @staticmethod
    def _scope(link):
        return link.id, link.telegram_user_id

    async def _topic(self, key):
        return await self._db(
            "SELECT thread_id,creation_event_id FROM personal_mirror_topics "
            "WHERE link_id=? AND chat_id=? AND dialog_id=?",
            key, one=True,
        )

    async def owns_topic(self, link, chat_id, thread_id) -> bool:
        if chat_id != link.telegram_user_id or not _positive_id(thread_id):
            return False
        return await self._dialog_for_thread((*self._scope(link), thread_id)) is not None

    async def _dialog_for_thread(self, key):
        row = await self._db(
            "SELECT dialog_id FROM personal_mirror_topics WHERE link_id=? AND chat_id=? AND thread_id=?",
            key, one=True,
        )
        return row["dialog_id"] if row is not None else None

    async def list_groups(self, link) -> list[dict]:
        groups = await self.bitrix.recent_groups(link)
        enabled = await self._db(
            "SELECT dialog_id,name FROM personal_mirror_groups WHERE link_id=? AND chat_id=?",
            self._scope(link),
        )
        enabled_groups = {row["dialog_id"]: row["name"] for row in enabled}
        # A previously enabled group can leave the recent list and still needs an off switch.
        return [
            {"dialog_id": dialog, "name": name, "enabled": dialog in enabled_groups}
            for dialog, name in (enabled_groups | groups).items()
        ]

    async def set_group(self, link, dialog_id, enabled) -> bool:
        if not isinstance(dialog_id, str) or not _GROUP_DIALOG.fullmatch(dialog_id):
            return False
        key = (*self._scope(link), dialog_id)
        async with self._locks[link.id]:
            current = await self._group(key)
            if enabled:
                if current is not None:
                    return True
                name = (await self.bitrix.recent_groups(link)).get(dialog_id)
                if name is None:
                    return False
                await self._db("INSERT INTO personal_mirror_groups VALUES (?,?,?,?,?)", (*key, time.time(), name))
            elif current is not None:
                await self._db(
                    "DELETE FROM personal_mirror_groups WHERE link_id=? AND chat_id=? AND dialog_id=?", key,
                )
            return True

    async def _group(self, key):
        row = await self._db(
            "SELECT enabled_at FROM personal_mirror_groups WHERE link_id=? AND chat_id=? AND dialog_id=?",
            key, one=True,
        )
        return row["enabled_at"] if row is not None else None

    async def handle_event(self, link, event) -> None:
        kind = event.get("type")
        if kind not in (_ADD, _UPDATE):
            return
        occurred_at = _timestamp(event.get("date"))
        # A whole-second timestamp may fall just before activation. Match the inbox cutoff.
        if occurred_at < link.enabled_at:
            return

        data = event.get("data")
        if not isinstance(data, dict):
            raise PersonalMirrorError("INVALID_PERSONAL_MESSAGE_EVENT", permanent=True)
        message, chat, user = data.get("message"), data.get("chat"), data.get("user")
        if not isinstance(message, dict) or not isinstance(chat, dict):
            raise PersonalMirrorError("INVALID_PERSONAL_MESSAGE_EVENT", permanent=True)
        event_id, message_id = _positive_id(event.get("id")), _positive_id(message.get("id"))
        chat_id, author_id = _positive_id(chat.get("id")), message.get("authorId")
        if event_id is None or message_id is None or chat_id is None or message.get("chatId") != chat_id:
            raise PersonalMirrorError("INVALID_PERSONAL_MESSAGE_EVENT", permanent=True)
        if type(author_id) is not int or author_id < 0:
            raise PersonalMirrorError("INVALID_PERSONAL_AUTHOR", permanent=True)

        dialog = chat.get("dialogId")
        if chat.get("type") == "private":
            if not isinstance(dialog, str) or not _PRIVATE_DIALOG.fullmatch(dialog):
                raise PersonalMirrorError("INVALID_PERSONAL_DIALOG", permanent=True)
            if author_id and author_id != link.bitrix_user_id:
                dialog = str(author_id)
        elif dialog != f"chat{chat_id}":
            raise PersonalMirrorError("INVALID_PERSONAL_DIALOG", permanent=True)
        group = dialog.startswith("chat")
        own = author_id == link.bitrix_user_id
        text = message.get("text") or ""
        if not isinstance(text, str):
            raise PersonalMirrorError("INVALID_PERSONAL_TEXT", permanent=True)
        text = text.strip()
        key = (*self._scope(link), dialog)
        message_key = (*key, message_id)

        async with self._locks[link.id]:
            if group:
                enabled_at = await self._group(key)
                if enabled_at is None or occurred_at < enabled_at:
                    return

            route = await self._topic(key)
            if kind == _UPDATE:
                if route is not None and route["thread_id"] is not None:
                    await self._edit_incoming(message_key, route["thread_id"], text, occurred_at, event_id)
                return

            if own:
                echo = await self._db(
                    "SELECT 1 FROM personal_mirror_outgoing WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=?",
                    message_key, one=True,
                )
                if echo is not None or route is None or route["thread_id"] is None:
                    return

            if message.get("date") is not None:
                created_at = _timestamp(message["date"])
                threshold = max(link.enabled_at, enabled_at) if group else link.enabled_at
                if created_at < threshold:
                    return

            params = message.get("params")
            file_ids = params.get("FILE_ID", []) if isinstance(params, dict) else []
            files = (
                list(dict.fromkeys(file_id for value in file_ids if (file_id := _positive_id(value))))
                if isinstance(file_ids, list) else []
            )
            if not text and not files:
                return

            author = user.get("name") if isinstance(user, dict) and user.get("id") == author_id else None
            if not isinstance(author, str) or not author.strip():
                author = f"Пользователь Битрикс24 {author_id}" if author_id else "Битрикс24"
            title = chat.get("name") if group else author
            if not isinstance(title, str) or not title.strip():
                title = dialog

            thread = route["thread_id"] if route is not None else None
            parts = files
            if not files or _telegram_length(f"Отправитель: {author[:128]}\n\n{text}") > _MAX_CAPTION:
                parts = [0, *files]

            uncertain = False
            for index, file_id in enumerate(parts):
                part_key = (*message_key, file_id)
                existing = await self._db(
                    "SELECT telegram_id FROM personal_mirror_incoming "
                    "WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=? AND file_id=?",
                    part_key, one=True,
                )
                if existing is not None:
                    if existing["telegram_id"] is None:
                        uncertain = True
                    continue
                if thread is None:
                    if route is not None:
                        if event_id == route["creation_event_id"]:
                            raise PersonalMirrorError("PERSONAL_TOPIC_UNCERTAIN", uncertain=True)
                        # A lost create response may leave an empty topic. Let the
                        # next incoming message establish a confirmed route.
                        await self._forget_topic(key, None)
                    thread = await self._create_topic(key, title, event_id)
                try:
                    try:
                        await self._deliver_part(link, part_key, thread, author, text, index == 0, own)
                    except BadRequest as exc:
                        if not _missing_topic(exc):
                            raise
                        await self._forget_topic(key, thread)
                        if own:
                            return
                        thread = await self._create_topic(key, title, event_id)
                        await self._deliver_part(link, part_key, thread, author, text, index == 0, own)
                except PersonalMirrorError as exc:
                    if exc.code != "PERSONAL_SEND_UNCERTAIN":
                        raise
                    uncertain = True
            if uncertain:
                raise PersonalMirrorError("PERSONAL_SEND_UNCERTAIN", uncertain=True)

    async def _create_topic(self, key, title, event_id):
        await self._db("INSERT INTO personal_mirror_topics VALUES (?,?,?,NULL,?)", (*key, event_id))
        try:
            topic = await self.bot.create_forum_topic(chat_id=key[1], name=" ".join(title.split())[:128] or key[2])
        except (BadRequest, Forbidden, RetryAfter):
            await self._forget_topic(key, None)
            raise
        except NetworkError:
            raise PersonalMirrorError("PERSONAL_TOPIC_UNCERTAIN", uncertain=True) from None
        thread = _positive_id(topic.message_thread_id)
        if thread is None:
            raise PersonalMirrorError("PERSONAL_TOPIC_UNCERTAIN", uncertain=True)
        await self._db(
            "UPDATE personal_mirror_topics SET thread_id=? WHERE link_id=? AND chat_id=? AND dialog_id=?",
            (thread, *key),
        )
        return thread

    async def _forget_topic(self, key, thread):
        await self._db(
            "DELETE FROM personal_mirror_topics WHERE link_id=? AND chat_id=? AND dialog_id=? AND thread_id IS ?",
            (*key, thread),
        )

    async def _deliver_part(self, link, key, thread, author, text, has_text, own):
        _, chat_id, dialog, _, file_id = key
        media, filename, content, notice = None, None, None, ""
        if file_id:
            try:
                content, file = await self.bitrix.download_attachment(link, dialog, file_id, self.max_file_size_bytes)
                filename = file.name
                if file.is_image:
                    media = "photo"
                elif file.file_type in ("video", "audio"):
                    media = file.file_type
                else:
                    media = "document"
            except PersonalBitrixError as exc:
                if not exc.permanent:
                    raise
                notice = f"Не удалось доставить вложение Битрикс24 №{file_id}."
        await self._db(
            "INSERT INTO personal_mirror_incoming "
            "(link_id,chat_id,dialog_id,bitrix_id,file_id,thread_id,author,has_text) VALUES (?,?,?,?,?,?,?,?)",
            (*key, thread, author, has_text),
        )
        options = {
            "chat_id": chat_id, "message_thread_id": thread, "disable_notification": own, "parse_mode": "HTML",
        }
        body = text if has_text else ""
        try:
            result = None
            for kind in (media, "document") if media and media != "document" else (media,):
                if kind is None:
                    break
                try:
                    result = await _with_body(
                        getattr(self.bot, f"send_{kind}"), "caption", author, body, _MAX_CAPTION,
                        **options, **{kind: content}, filename=filename,
                    )
                    media = kind
                    break
                except BadRequest as exc:
                    if _missing_topic(exc):
                        raise
                    notice = f"Не удалось доставить вложение «{filename}»."
            if result is None:
                media = None
                result = await _with_body(
                    self.bot.send_message, "text", author, body, _MAX_TEXT, notice,
                    **options, disable_web_page_preview=True,
                )
        except (BadRequest, Forbidden, RetryAfter):
            await self._db(
                "DELETE FROM personal_mirror_incoming "
                "WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=? AND file_id=? AND telegram_id IS NULL",
                key,
            )
            raise
        except NetworkError:
            raise PersonalMirrorError("PERSONAL_SEND_UNCERTAIN", uncertain=True) from None

        telegram_id = _positive_id(result.message_id)
        if telegram_id is None:
            raise PersonalMirrorError("PERSONAL_SEND_UNCERTAIN", uncertain=True)
        await self._db(
            "UPDATE personal_mirror_incoming SET telegram_id=?,kind=?,notice=? "
            "WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=? AND file_id=?",
            (telegram_id, media or "text", notice if not media else "", *key),
        )

    async def _edit_incoming(self, key, thread, text, occurred_at, event_id):
        row = await self._db(
            "SELECT * FROM personal_mirror_incoming WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=? "
            "AND thread_id=? AND has_text=1 AND telegram_id IS NOT NULL",
            (*key, thread), one=True,
        )
        if row is None or (occurred_at, event_id) <= (row["last_edit_at"], row["last_edit_id"]):
            return

        options = {"chat_id": row["chat_id"], "message_id": row["telegram_id"], "parse_mode": "HTML"}
        try:
            if row["kind"] == "text":
                await _with_body(
                    self.bot.edit_message_text, "text", row["author"], text, _MAX_TEXT, row["notice"],
                    **options, disable_web_page_preview=True,
                )
            else:
                await _with_body(self.bot.edit_message_caption, "caption", row["author"], text, _MAX_CAPTION, **options)
        except BadRequest as exc:
            reason = str(exc).casefold()
            if "message to edit not found" in reason:
                return
            if "message is not modified" not in reason:
                raise
        except NetworkError:
            # Repeating this edit with identical content has no duplicate side effect.
            raise PersonalMirrorError("PERSONAL_EDIT_UNCONFIRMED") from None
        await self._db(
            "UPDATE personal_mirror_incoming SET last_edit_at=?,last_edit_id=? "
            "WHERE link_id=? AND chat_id=? AND dialog_id=? AND bitrix_id=? AND file_id=?",
            (occurred_at, event_id, *key, row["file_id"]),
        )

    @staticmethod
    def _valid_message(link, message: Message) -> bool:
        return bool(
            message.chat.type == "private"
            and message.chat_id == link.telegram_user_id
            and message.from_user is not None
            and message.from_user.id == link.telegram_user_id
            and not message.from_user.is_bot
            and message.is_topic_message
            and _positive_id(message.message_thread_id)
            and _positive_id(message.message_id)
        )

    async def _notice(self, message, text) -> bool:
        await self.bot.send_message(
            chat_id=message.chat_id, message_thread_id=message.message_thread_id, text=text,
            reply_parameters=ReplyParameters(message.message_id, allow_sending_without_reply=True),
        )
        return False

    async def _reply_dialog(self, key, message):
        dialog = await self._dialog_for_thread(key)
        if dialog is None:
            return None
        if _GROUP_DIALOG.fullmatch(dialog) and await self._group((*key[:2], dialog)) is None:
            await self._notice(message, "Доставка для этого группового чата выключена.")
            return None
        return dialog

    async def reply(self, link, message: Message) -> bool:
        if not self._valid_message(link, message):
            return False
        key = (*self._scope(link), message.message_thread_id)
        message_key = (*key, message.message_id)
        async with self._locks[link.id]:
            dialog = await self._reply_dialog(key, message)
            if dialog is None:
                return False
            sent = await self._outgoing(message_key)
            if sent is not None:
                if sent["bitrix_id"] is not None:
                    return True
                return await self._uncertain_reply(message)

            quoted = message.reply_to_message
            reply_id = None
            if quoted is not None and quoted.chat_id == message.chat_id and quoted.message_thread_id in (None, key[2]):
                quote_key = (*key, quoted.message_id, dialog)
                source = await self._db(
                    "SELECT bitrix_id FROM personal_mirror_incoming "
                    "WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=? AND dialog_id=? "
                    "UNION ALL SELECT bitrix_id FROM personal_mirror_outgoing "
                    "WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=? AND dialog_id=?",
                    (*quote_key, *quote_key), one=True,
                )
                if source is not None:
                    reply_id = source["bitrix_id"]

            for media, label in _UNSUPPORTED_MEDIA.items():
                attachment = getattr(message, media, None)
                if attachment:
                    name = getattr(attachment, "file_name", None) or label
                    return await self._notice(
                        message, f"Вложение «{name[:160]}» не отправлено. Этот формат пока не поддерживается.",
                    )
            filename = None
            content = None
            for media, extension in _UPLOAD_EXTENSIONS.items():
                attachment = getattr(message, media, None)
                if not attachment:
                    continue
                if media == "photo":
                    attachment = attachment[-1]
                filename = getattr(attachment, "file_name", None) or f"{media}_{message.message_id}{extension}"
                filename = filename.replace("\\", "/").rsplit("/", 1)[-1] or f"{media}_{message.message_id}{extension}"
                try:
                    content = await self._download_reply_file(attachment)
                except (TelegramError, ValueError):
                    return await self._notice(message, f"Не удалось загрузить вложение «{filename[:160]}» из Telegram.")
                break

            text = (message.text or message.caption or "").strip()
            if not text and content is None:
                return await self._notice(message, "В ответе нет текста для отправки в Битрикс24.")
            await self._db(
                "INSERT INTO personal_mirror_outgoing (link_id,chat_id,thread_id,telegram_id,dialog_id) "
                "VALUES (?,?,?,?,?)", (*message_key, dialog),
            )
            try:
                if filename is not None and content is not None:
                    bitrix_id = await self.bitrix.send_file(link, dialog, filename, content, text)
                else:
                    bitrix_id = await self.bitrix.send_reply(link, dialog, reply_id, text)
            except PersonalBitrixError as exc:
                if exc.uncertain:
                    return await self._uncertain_reply(message, filename)
                await self._db(
                    "DELETE FROM personal_mirror_outgoing WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=?",
                    message_key,
                )
                failure = (f"Не удалось отправить вложение «{filename[:160]}» в Битрикс24."
                           if filename else "Не удалось отправить ответ в Битрикс24.")
                return await self._notice(message, failure)
            await self._db(
                "UPDATE personal_mirror_outgoing SET bitrix_id=?,revision=? "
                "WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=?",
                (bitrix_id, hashlib.sha256(text.encode()).hexdigest(), *message_key),
            )
            return True

    async def _outgoing(self, key):
        return await self._db(
            "SELECT bitrix_id,revision,edit_at,edit_state FROM personal_mirror_outgoing "
            "WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=?",
            key, one=True,
        )

    async def _download_reply_file(self, attachment) -> bytes:
        if (attachment.file_size or 0) > self.max_file_size_bytes:
            raise ValueError("File exceeds the upload limit")
        telegram_file = await self.bot.get_file(attachment.file_id)
        if (telegram_file.file_size or 0) > self.max_file_size_bytes:
            raise ValueError("File exceeds the upload limit")
        content = await telegram_file.download_as_bytearray()
        if not content or len(content) > self.max_file_size_bytes:
            raise ValueError("File is empty or exceeds the upload limit")
        return bytes(content)

    async def _uncertain_reply(self, message, filename=None):
        subject = f"отправку вложения «{filename[:160]}»" if filename else "отправку"
        return await self._notice(message, f"Битрикс24 не подтвердил {subject}. Проверьте ответ в исходном чате.")

    async def edit_reply(self, link, message: Message) -> bool:
        if not self._valid_message(link, message):
            return False
        key = (*self._scope(link), message.message_thread_id)
        message_key = (*key, message.message_id)
        async with self._locks[link.id]:
            if await self._reply_dialog(key, message) is None:
                return False
            sent = await self._outgoing(message_key)
            if sent is None:
                return await self._notice(message, "Не нашёл отправленный ответ в Битрикс24.")
            if sent["bitrix_id"] is None:
                return await self._uncertain_reply(message)
            text = (message.text or message.caption or "").strip()
            if not text:
                return await self._notice(message, "Для правки ответа нужен непустой текст.")
            revision = hashlib.sha256(text.encode()).hexdigest()
            edited_at = message.edit_date.timestamp() if message.edit_date else time.time()
            if edited_at < sent["edit_at"]:
                return True
            if revision == sent["revision"]:
                if sent["edit_state"] == "pending":
                    return await self._uncertain_edit(message)
                if sent["edit_state"] == "rejected" and edited_at == sent["edit_at"]:
                    return await self._notice(message, "Не удалось изменить ответ в Битрикс24.")
                if sent["edit_state"] == "done":
                    await self._record_outgoing_edit(message_key, revision, edited_at, "done")
                    return True

            await self._record_outgoing_edit(message_key, revision, edited_at, "pending")
            try:
                await self.bitrix.update_reply(link, sent["bitrix_id"], text)
            except PersonalBitrixError as exc:
                if exc.uncertain:
                    return await self._uncertain_edit(message)
                await self._record_outgoing_edit(message_key, revision, edited_at, "rejected")
                return await self._notice(message, "Не удалось изменить ответ в Битрикс24.")
            await self._record_outgoing_edit(message_key, revision, edited_at, "done")
            return True

    async def _uncertain_edit(self, message):
        return await self._notice(message, "Битрикс24 не подтвердил правку. Проверьте ответ в исходном чате.")

    async def _record_outgoing_edit(self, key, revision, edited_at, state):
        await self._db(
            "UPDATE personal_mirror_outgoing SET revision=?,edit_at=?,edit_state=? "
            "WHERE link_id=? AND chat_id=? AND thread_id=? AND telegram_id=?",
            (revision, edited_at, state, *key),
        )
