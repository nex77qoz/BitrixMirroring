from __future__ import annotations

import asyncio
import base64
import logging
from email.message import Message as HeaderMessage
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from typing import Any, Optional, cast

from bitrix_events import EventContractError

import httpx

from models import BitrixDialogSnapshot, BitrixFile, BitrixMessage, BitrixUser
from settings import Settings

logger = logging.getLogger("tg-bitrix-mirror")
BITRIX_MESSAGES_PAGE_LIMIT = 50


class BitrixAPIError(RuntimeError):
    def __init__(self, code: str, *, delivery_rejected: bool = False):
        self.delivery_rejected = delivery_rejected
        self.code = code if code.replace("_", "").isalnum() else "BITRIX_API_ERROR"
        super().__init__(self.code)



class BitrixClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = httpx.AsyncClient(
            timeout=settings.request_timeout_seconds,
            proxy=settings.socks5_proxy_url,
        )
        self._request_semaphore = asyncio.Semaphore(settings.bitrix_max_concurrent_requests)
    async def validate_bot(self) -> dict:
        data = await self._call("imbot.v2.Bot.get", self._bot_auth())
        bot = (data.get("result") or {}).get("bot")
        if not isinstance(bot, dict) or bot.get("id") != self.settings.bitrix_bot_id:
            raise ValueError("Bot registration not found for BITRIX_BOT_ID")
        # A foreign token may receive a public, shortened Bot object without eventMode.
        if "eventMode" not in bot:
            raise ValueError("BITRIX_BOT_TOKEN does not prove ownership: Bot.get returned no eventMode")
        if self.settings.bitrix_event_mode == "fetch":
            if bot.get("type") != "supervisor" or bot.get("eventMode") != "fetch":
                raise ValueError("Fetch requires a v2-registered supervisor bot with eventMode=fetch")
            if bot.get("isReactionsEnabled") is not True:
                raise ValueError("Fetch requires isReactionsEnabled=true for bot-message reactions")
        return {key: bot.get(key) for key in ("id", "code", "type", "eventMode", "isReactionsEnabled")}

    def _bot_auth(self) -> dict:
        if not self.settings.bitrix_bot_token:
            raise ValueError("BITRIX_BOT_TOKEN is required; CLIENT_ID is not a bot token")
        return {"botId": self.settings.bitrix_bot_id, "botToken": self.settings.bitrix_bot_token}

    async def get_bot_chat(self, dialog_id: str) -> dict:
        data = await self._call("imbot.v2.Chat.get", {**self._bot_auth(), "dialogId": dialog_id})
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("chat"), dict):
            raise EventContractError("INVALID_CHAT_RESPONSE")
        return result

    async def get_bot_members(self, dialog_id: str) -> list[dict]:
        data = await self._call("imbot.v2.Chat.User.list", {
            **self._bot_auth(), "dialogId": dialog_id, "limit": 200})
        result = data.get("result")
        if not isinstance(result, list):
            raise EventContractError("INVALID_CHAT_MEMBERS_RESPONSE")
        return result

    async def get_events(self, *, offset: int, limit: int) -> dict:
        data = await self._call("imbot.v2.Event.get", {
            **self._bot_auth(), "offset": offset, "limit": limit, "withUserEvents": False})
        result = data.get("result")
        if not isinstance(result, dict):
            raise EventContractError("INVALID_EVENT_RESPONSE")
        return result

    async def get_bot_message(self, message_id: int) -> dict:
        data = await self._call("imbot.v2.Chat.Message.get", {**self._bot_auth(), "messageId": message_id})
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("message"), dict):
            raise EventContractError("INVALID_MESSAGE_RESPONSE")
        return result

    async def get_bot_message_context(self, message_id: int, *, range_size: int = 1) -> dict:
        data = await self._call("imbot.v2.Chat.Message.getContext", {
            **self._bot_auth(), "messageId": message_id, "range": max(1, min(range_size, 50))})
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
            raise EventContractError("INVALID_CONTEXT_RESPONSE")
        return result

    @staticmethod
    def snapshot_from_v2(data: dict) -> BitrixDialogSnapshot:
        payload = data.get("message")
        if not isinstance(payload, dict):
            raise EventContractError("EVENT_MESSAGE_MISSING")
        message = BitrixMessage.from_api_payload(payload)
        if message is None:
            raise EventContractError("EVENT_MESSAGE_ID_MISSING")
        raw_user = data.get("user") or {}
        user = BitrixUser.from_api_payload(raw_user) if isinstance(raw_user, dict) else None
        # v2 supplies FILE_ID in params, not the legacy history's file directory.
        files = {file_id: BitrixFile(file_id, f"file_{file_id}", None, None, "file", False,
                                    message.author_id) for file_id in message.file_ids}
        return BitrixDialogSnapshot([message], {user.user_id: user} if user else {}, files)

    async def close(self) -> None:
        await self._client.aclose()

    async def send_message(self, text: str, *, dialog_id: str, reply_id: Optional[int] = None) -> int:
        fields: dict[str, Any] = {
            "message": text,
            "system": False,
            "urlPreview": not self.settings.disable_link_preview,
        }
        if reply_id is not None:
            fields["replyId"] = reply_id
        payload: dict[str, Any] = {
            "botId": self.settings.bitrix_bot_id,
            "botToken": self.settings.bitrix_bot_token,
            "dialogId": dialog_id,
            "fields": fields,
        }
        data = await self._call("imbot.v2.Chat.Message.send", payload, retry_safe=self.settings.bitrix_event_mode != "fetch")
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected Bitrix response: {data}")
        message_id = result.get("id")
        if not isinstance(message_id, int):
            raise RuntimeError(f"Missing id in imbot.v2.Chat.Message.send response: {data}")
        return message_id

    async def update_message(self, *, message_id: int, text: str) -> None:
        payload: dict[str, Any] = {
            "botId": self.settings.bitrix_bot_id,
            "botToken": self.settings.bitrix_bot_token,
            "messageId": message_id,
            "fields": {
                "message": text,
                "urlPreview": not self.settings.disable_link_preview,
            },
        }
        data = await self._call("imbot.v2.Chat.Message.update", payload)
        result = data.get("result")
        if result is not True and not (isinstance(result, dict) and result.get("result") is True):
            raise BitrixAPIError("INVALID_BOOLEAN_RESPONSE")

    async def set_message_like(self, message_id: int, *, liked: bool) -> None:
        method = "imbot.v2.Chat.Message.Reaction.add" if liked else "imbot.v2.Chat.Message.Reaction.delete"
        payload: dict[str, Any] = {
            "botId": self.settings.bitrix_bot_id,
            "botToken": self.settings.bitrix_bot_token,
            "messageId": message_id,
            "reaction": "like",
        }
        try:
            data = await self._call(method, payload)
        except RuntimeError as exc:
            err = str(exc)
            if "REACTION_ALREADY_SET" in err or "REACTION_NOT_FOUND" in err:
                return
            raise
        result = data.get("result")
        if result is not True and not (isinstance(result, dict) and result.get("result") is True):
            raise BitrixAPIError("INVALID_BOOLEAN_RESPONSE")

    async def send_photo(self, *, caption: str, filename: str, content: bytes, dialog_id: str) -> int:
        encoded = base64.b64encode(content).decode("ascii")
        return await self._upload_file(
            dialog_id=dialog_id,
            filename=filename,
            encoded=encoded,
            caption=caption,
        )

    async def _upload_file(self, *, dialog_id: str, filename: str, encoded: str, caption: str) -> int:
        file_fields: dict[str, Any] = {
            "name": filename,
            "content": encoded,
            "message": caption,
        }
        payload: dict[str, Any] = {
            "botId": self.settings.bitrix_bot_id,
            "botToken": self.settings.bitrix_bot_token,
            "dialogId": dialog_id,
            "fields": file_fields,
        }
        data = await self._call("imbot.v2.File.upload", payload, retry_safe=self.settings.bitrix_event_mode != "fetch")
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected Bitrix response for imbot.v2.File.upload: {data}")
        message_id = result.get("messageId")
        if not isinstance(message_id, int):
            raise RuntimeError(f"Missing messageId in imbot.v2.File.upload response: {data}")
        return message_id

    async def get_latest_message_id(self, *, dialog_id: str) -> Optional[int]:
        snapshot = await self.get_messages_page(dialog_id=dialog_id, limit=1)
        return max((message.message_id for message in snapshot.messages), default=None)

    async def get_recent_messages(self, *, dialog_id: str, limit_total: int) -> BitrixDialogSnapshot:
        effective_limit = max(1, limit_total)
        aggregate = BitrixDialogSnapshot(messages=[], users_by_id={}, files_by_id={})
        next_last_id: Optional[int] = None

        while len(aggregate.messages) < effective_limit:
            page_limit = min(BITRIX_MESSAGES_PAGE_LIMIT, effective_limit - len(aggregate.messages))
            page = await self.get_messages_page(dialog_id=dialog_id, last_id=next_last_id, limit=page_limit)
            if not page.messages:
                break
            aggregate = self._merge_snapshots(aggregate, page)
            if len(page.messages) < page_limit:
                break
            next_last_id = min(message.message_id for message in page.messages)

        if len(aggregate.messages) > effective_limit:
            trimmed_messages = sorted(aggregate.messages, key=lambda item: item.message_id)[-effective_limit:]
            return BitrixDialogSnapshot(
                messages=trimmed_messages,
                users_by_id=aggregate.users_by_id,
                files_by_id=aggregate.files_by_id,
            )
        return aggregate

    async def get_messages_after(self, *, dialog_id: str, after_id: int) -> BitrixDialogSnapshot:
        next_first_id = after_id
        aggregate = BitrixDialogSnapshot(messages=[], users_by_id={}, files_by_id={})

        while True:
            page = await self.get_messages_page(
                dialog_id=dialog_id,
                first_id=next_first_id,
                limit=BITRIX_MESSAGES_PAGE_LIMIT,
            )
            if not page.messages:
                break
            aggregate = self._merge_snapshots(aggregate, page)
            if len(page.messages) < BITRIX_MESSAGES_PAGE_LIMIT:
                break
            next_first_id = max(message.message_id for message in page.messages)

        return aggregate

    async def get_messages_page(
        self,
        *,
        dialog_id: str,
        first_id: Optional[int] = None,
        last_id: Optional[int] = None,
        limit: int = BITRIX_MESSAGES_PAGE_LIMIT,
    ) -> BitrixDialogSnapshot:
        if self.settings.bitrix_event_mode == "fetch":
            raise RuntimeError("User-owned history is disabled in fetch mode")
        payload: dict[str, Any] = {
            "DIALOG_ID": dialog_id,
            "LIMIT": max(1, min(limit, BITRIX_MESSAGES_PAGE_LIMIT)),
        }
        if first_id is not None:
            payload["FIRST_ID"] = first_id
        if last_id is not None:
            payload["LAST_ID"] = last_id
        data = await self._call("im.dialog.messages.get", payload)
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected Bitrix response: {data}")

        messages = result.get("messages", [])
        if not isinstance(messages, list):
            raise RuntimeError(f"Unexpected Bitrix messages payload: {data}")

        users = result.get("users", [])
        if not isinstance(users, list):
            raise RuntimeError(f"Unexpected Bitrix users payload: {data}")

        raw_files = result.get("files", [])
        if not isinstance(raw_files, (list, dict)):
            raise RuntimeError(f"Unexpected Bitrix files payload: {data}")

        for payload_item in messages:
            logger.debug("RAW Bitrix message payload: %s", payload_item)

        parsed_messages = [
            message
            for payload_item in messages
            if isinstance(payload_item, dict)
            for message in [BitrixMessage.from_api_payload(payload_item)]
            if message is not None
        ]
        parsed_messages.sort(key=lambda item: item.message_id)
        users_by_id = {
            user.user_id: user
            for payload_item in users
            if isinstance(payload_item, dict)
            for user in [BitrixUser.from_api_payload(payload_item)]
            if user is not None
        }
        file_items = raw_files.values() if isinstance(raw_files, dict) else raw_files
        files_by_id = {
            file.file_id: file
            for payload_item in file_items
            if isinstance(payload_item, dict)
            for file in [BitrixFile.from_api_payload(payload_item)]
            if file is not None
        }

        return BitrixDialogSnapshot(messages=parsed_messages, users_by_id=users_by_id, files_by_id=files_by_id)

    async def download_bot_attachment(self, file_id: int) -> tuple[bytes, BitrixFile]:
        url = await self._get_file_download_url(file_id)
        try:
            async with self._request_semaphore:
                async with self._client.stream("GET", url) as response:
                    response.raise_for_status()
                    header = HeaderMessage()
                    header["Content-Disposition"] = response.headers.get("Content-Disposition", "")
                    name = header.get_filename() or unquote(PurePosixPath(urlsplit(url).path).name) or f"file_{file_id}"
                    name = name.replace("\\", "/").rsplit("/", 1)[-1]
                    mime = response.headers.get("Content-Type", "application/octet-stream").split(";", 1)[0]
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > self.settings.max_file_size_bytes:
                            raise EventContractError("ATTACHMENT_TOO_LARGE")
            kind = mime.split("/", 1)[0] if mime.startswith(("image/", "video/", "audio/")) else "file"
            info = BitrixFile(file_id, name, url, mime, kind, kind == "image")
            return bytes(chunks), info
        except httpx.HTTPError as exc:
            raise BitrixAPIError(type(exc).__name__) from None

    async def download_file(self, url: str) -> bytes:
        for attempt in range(1, self.settings.bitrix_retry_attempts + 1):
            try:
                async with self._request_semaphore:
                    response = await self._client.get(url)
                response.raise_for_status()
                return response.content
            except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError, httpx.HTTPStatusError) as exc:
                is_last_attempt = attempt >= self.settings.bitrix_retry_attempts
                if is_last_attempt:
                    raise
                logger.warning(
                    "Bitrix file download failed on attempt %s/%s: %s",
                    attempt,
                    self.settings.bitrix_retry_attempts,
                    exc,
                )
                await asyncio.sleep(self.settings.bitrix_retry_base_delay_seconds)
        raise RuntimeError(f"Bitrix file download exhausted retries for {url}")

    async def download_file_by_id(self, file_id: int, fallback_url: Optional[str] = None) -> bytes:
        primary_url: Optional[str] = None
        try:
            primary_url = await self._get_file_download_url(file_id)
        except Exception as exc:
            logger.warning("Failed to resolve download URL for Bitrix file_id=%s: %s", file_id, exc)

        candidate_urls = [u for u in (primary_url, fallback_url) if u]
        if not candidate_urls:
            raise RuntimeError(f"Unable to download Bitrix file_id={file_id}: no URLs resolved")

        errors: list[str] = []
        for url in candidate_urls:
            try:
                return await self.download_file(url)
            except Exception as exc:
                logger.warning("Failed to download Bitrix file_id=%s using %s: %s", file_id, url, exc)
                errors.append(f"{url}: {exc}")

        raise RuntimeError(
            f"Unable to download Bitrix file_id={file_id}. Tried: {' | '.join(errors)}"
        )

    async def get_message_reply_id(self, *, dialog_id: str, message_id: int) -> Optional[int]:
        """Fetch REPLY_ID for a specific message via im.dialog.messages.search.

        im.dialog.messages.get does not return REPLY_ID in params,
        but im.dialog.messages.search does.
        """
        if self.settings.bitrix_event_mode == "fetch":
            result = await self.get_bot_message(message_id)
            message = BitrixMessage.from_api_payload(result["message"])
            return message.reply_id if message else None
        chat_id_str = dialog_id.replace("chat", "")
        if not chat_id_str.isdigit():
            logger.debug("Cannot extract chat_id from dialog_id=%s for reply lookup", dialog_id)
            return None
        chat_id = int(chat_id_str)

        payload: dict[str, Any] = {
            "CHAT_ID": chat_id,
            "LAST_ID": message_id + 1,
            "LIMIT": 1,
            "ORDER": {"ID": "DESC"},
        }
        try:
            data = await self._call("im.dialog.messages.search", payload)
        except Exception:
            logger.warning("Failed to fetch reply_id via search for message %s", message_id, exc_info=True)
            return None

        result = data.get("result")
        if not isinstance(result, dict):
            return None

        messages = result.get("messages", [])
        if not isinstance(messages, list):
            return None

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("id") != message_id:
                continue
            params = msg.get("params")
            if not isinstance(params, dict):
                continue
            for key in ("REPLY_ID", "replyId", "reply_id"):
                raw = params.get(key)
                if isinstance(raw, int) and raw > 0:
                    return raw
                if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) > 0:
                    return int(raw.strip())
        return None

    async def _get_file_download_url(self, file_id: int) -> str:
        payload: dict[str, Any] = {
            "botId": self.settings.bitrix_bot_id,
            "botToken": self.settings.bitrix_bot_token,
            "fileId": file_id,
        }
        data = await self._call("imbot.v2.File.download", payload)
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected Bitrix response for imbot.v2.File.download: {data}")
        download_url = result.get("downloadUrl")
        if not isinstance(download_url, str) or not download_url.strip():
            raise RuntimeError(f"Missing downloadUrl in imbot.v2.File.download response: {data}")
        return download_url.strip()

    async def _call(self, method: str, payload: dict[str, Any], *, retry_safe: bool = True) -> dict[str, Any]:
        url = f"{self.settings.bitrix_webhook_base}/{method}"
        delay = self.settings.bitrix_retry_base_delay_seconds

        for attempt in range(1, self.settings.bitrix_retry_attempts + 1):
            try:
                async with self._request_semaphore:
                    response = await self._client.post(url, json=payload)

                if response.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"Temporary Bitrix HTTP error: {response.status_code}",
                        request=response.request,
                        response=response,
                    )

                try:
                    data = response.json()
                except ValueError:
                    response.raise_for_status()
                    raise BitrixAPIError("INVALID_JSON_RESPONSE") from None
                if not isinstance(data, dict):
                    raise BitrixAPIError("INVALID_REST_RESPONSE")
                if "error" in data:
                    error_code = str(data.get("error") or "")
                    raise BitrixAPIError(error_code, delivery_rejected=True)
                response.raise_for_status()
                return data
            except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError, httpx.HTTPStatusError, RuntimeError) as exc:
                is_last_attempt = attempt >= self.settings.bitrix_retry_attempts
                is_retryable = self._is_retryable_exception(exc)
                if is_last_attempt or not is_retryable or not retry_safe:
                    if isinstance(exc, httpx.HTTPError):
                        code = f"HTTP_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                        raise BitrixAPIError(code) from None
                    raise
                logger.warning(
                    "Bitrix call %s failed on attempt %s/%s: %s. Retrying in %.1fs",
                    method,
                    attempt,
                    self.settings.bitrix_retry_attempts,
                    getattr(exc, "code", type(exc).__name__),
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.settings.bitrix_retry_max_delay_seconds)

        raise RuntimeError(f"Bitrix call {method} exhausted retries without returning a response")

    def _merge_snapshots(
        self,
        current: BitrixDialogSnapshot,
        new_page: BitrixDialogSnapshot,
    ) -> BitrixDialogSnapshot:
        messages_by_id = {message.message_id: message for message in current.messages}
        messages_by_id.update({message.message_id: message for message in new_page.messages})
        merged_messages = sorted(messages_by_id.values(), key=lambda item: item.message_id)
        merged_users = dict(current.users_by_id)
        merged_users.update(new_page.users_by_id)
        merged_files = dict(current.files_by_id)
        merged_files.update(new_page.files_by_id)
        return BitrixDialogSnapshot(
            messages=merged_messages,
            users_by_id=merged_users,
            files_by_id=merged_files,
        )

    def _is_retryable_exception(self, exc: Exception) -> bool:
        if isinstance(exc, BitrixAPIError):
            return exc.code in {"QUERY_LIMIT_EXCEEDED", "TEMPORARY_ERROR"}
        if isinstance(exc, RuntimeError):
            return str(exc).startswith("Temporary Bitrix error:")
        if isinstance(exc, httpx.HTTPStatusError):
            http_status_error = cast(httpx.HTTPStatusError, exc)
            response = http_status_error.response
            status_code = response.status_code
            return status_code >= 500 or status_code in {408, 429}
        return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError))

