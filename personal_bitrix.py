"""User-authorized Bitrix calls for the personal mirror."""

import base64
from contextlib import asynccontextmanager
from email.message import Message
from urllib.parse import urlsplit

import httpx

from models import BitrixFile


class PersonalBitrixError(RuntimeError):
    def __init__(self, code: str, *, permanent: bool = False, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.permanent = permanent
        self.uncertain = uncertain
        self.delivery_rejected = not (permanent or uncertain)


class PersonalBitrix:
    def __init__(self, auth, http: httpx.AsyncClient | None = None):
        self.auth = auth
        self.http = http

    @property
    def portal_url(self) -> str:
        value = self.auth.portal_url.rstrip("/")
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
            raise PersonalBitrixError("INVALID_PERSONAL_PORTAL", permanent=True)
        return value

    @asynccontextmanager
    async def _client(self):
        if self.http is None:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                yield client
        else:
            yield self.http

    async def call(self, link, method: str, payload: dict, *, mutation: bool = False):
        url = f"{self.portal_url}/rest/{method}"
        try:
            token = await self.auth.get_access_token(link)
        except Exception:
            if not mutation:
                raise
            raise PersonalBitrixError("BITRIX_AUTH_UNAVAILABLE") from None
        try:
            async with self._client() as client:
                response = await client.post(url, json={**payload, "auth": token}, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PersonalBitrixError("BITRIX_CONNECTION_FAILED") from None
        except httpx.HTTPError:
            raise PersonalBitrixError("BITRIX_TRANSPORT_ERROR", uncertain=mutation) from None

        # A gateway/server error may be returned after the upstream write succeeds.
        if response.status_code == 408 or response.status_code >= 500 or response.is_redirect:
            raise PersonalBitrixError("BITRIX_SERVER_ERROR", uncertain=mutation)
        if response.status_code == 429:
            raise PersonalBitrixError("BITRIX_RATE_LIMIT")
        try:
            body = response.json()
        except ValueError:
            body = None

        if isinstance(body, dict) and body.get("error"):
            throttled = body["error"] in ("QUERY_LIMIT_EXCEEDED", "OPERATION_TIME_LIMIT")
            raise PersonalBitrixError("BITRIX_REJECTED", permanent=not throttled)
        if response.is_client_error:
            raise PersonalBitrixError("BITRIX_REJECTED", permanent=True)
        if not isinstance(body, dict) or "result" not in body:
            raise PersonalBitrixError("INVALID_BITRIX_RESULT", uncertain=mutation)
        return body["result"]

    async def send_reply(self, link, dialog_id: str, reply_id: int | None, text: str) -> int:
        fields = {"DIALOG_ID": dialog_id, "MESSAGE": text}
        if reply_id is not None:
            fields["REPLY_ID"] = reply_id
        result = await self.call(link, "im.message.add", fields, mutation=True)
        if type(result) is not int or result <= 0:
            raise PersonalBitrixError("INVALID_BITRIX_MESSAGE_ID", uncertain=True)
        return result

    async def update_reply(self, link, message_id: int, text: str) -> None:
        result = await self.call(link, "im.message.update", {
            "MESSAGE_ID": message_id, "MESSAGE": text,
        }, mutation=True)
        if result is False:
            raise PersonalBitrixError("BITRIX_EDIT_REJECTED", permanent=True)
        if result is not True:
            raise PersonalBitrixError("INVALID_BITRIX_EDIT_RESULT", uncertain=True)

    async def send_file(self, link, dialog_id: str, name: str, content: bytes, caption: str) -> int:
        fields = {"name": name, "content": base64.b64encode(content).decode("ascii")}
        if caption:
            fields["message"] = caption
        result = await self.call(link, "im.v2.File.upload", {
            "dialogId": dialog_id, "fields": fields,
        }, mutation=True)
        message_id = result.get("messageId") if isinstance(result, dict) else None
        if type(message_id) is not int or message_id <= 0:
            raise PersonalBitrixError("INVALID_BITRIX_MESSAGE_ID", uncertain=True)
        return message_id

    async def recent_groups(self, link) -> dict[str, str]:
        groups = {}
        limit = 50
        offset = 0
        while True:
            page = await self.call(link, "im.recent.list", {
                "SKIP_DIALOG": "Y", "SKIP_OPENLINES": "Y", "SKIP_CHAT": "N",
                "OFFSET": offset, "LIMIT": limit,
            })
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise PersonalBitrixError("INVALID_BITRIX_RECENT_LIST", permanent=True)
            for item in page["items"]:
                if not isinstance(item, dict):
                    continue
                dialog = item.get("id")
                chat_id = item.get("chat_id")
                if item.get("type") == "chat" and type(chat_id) is int and chat_id > 0 and dialog == f"chat{chat_id}":
                    groups.setdefault(dialog, str(item.get("title") or dialog))
            has_more = page.get("hasMore", page.get("hasMorePages"))
            if has_more is False:
                return groups
            if has_more is not True:
                raise PersonalBitrixError("INVALID_BITRIX_RECENT_PAGINATION", permanent=True)
            # Bitrix applies LIMIT before grouping duplicate dialogs in the result.
            offset += limit

    async def download_attachment(self, link, dialog: str, file_id: int, limit: int) -> tuple[bytes, BitrixFile]:
        result = await self.call(link, "im.v2.File.download", {"dialogId": dialog, "fileId": file_id})
        url = result.get("downloadUrl") if isinstance(result, dict) else None
        if not isinstance(url, str):
            raise PersonalBitrixError("INVALID_BITRIX_DOWNLOAD_URL", permanent=True)
        try:
            download = httpx.URL(url)
            portal = httpx.URL(self.portal_url)
        except httpx.InvalidURL:
            raise PersonalBitrixError("INVALID_BITRIX_DOWNLOAD_URL", permanent=True) from None
        if (
            (download.scheme, download.host, download.port) != (portal.scheme, portal.host, portal.port)
            or download.userinfo
        ):
            raise PersonalBitrixError("INVALID_BITRIX_DOWNLOAD_ORIGIN", permanent=True)

        try:
            async with self._client() as client:
                async with client.stream("GET", download, follow_redirects=False) as response:
                    response.raise_for_status()
                    disposition = Message()
                    disposition["Content-Disposition"] = response.headers.get("Content-Disposition", "")
                    name = (disposition.get_filename() or f"file_{file_id}").replace("\\", "/").rsplit("/", 1)[-1]
                    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > limit:
                            raise PersonalBitrixError("ATTACHMENT_TOO_LARGE", permanent=True)
                        content.extend(chunk)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise PersonalBitrixError("BITRIX_DOWNLOAD_REJECTED", permanent=status < 500 and status != 429) from None
        except httpx.HTTPError:
            raise PersonalBitrixError("BITRIX_DOWNLOAD_FAILED") from None

        info = BitrixFile.from_api_payload({"id": file_id, "name": name, "mime_type": mime, "type": mime.split("/")[0]})
        assert info is not None
        return bytes(content), info
