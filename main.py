from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Request
from telegram import Update
from telegram.ext import AIORateLimiter, Application, CallbackQueryHandler, CommandHandler, MessageHandler, MessageReactionHandler, filters
from telegram.request import HTTPXRequest
import uvicorn

from bitrix_client import BitrixClient
from handlers import cmd_clear, cmd_connect, cmd_disconnect, cmd_start, cmd_whereami, on_admin_callback, on_edited_message, on_message, on_message_reaction, on_private_admin_message
from mirror_service import MirrorService
from mirror_state_store import MirrorStateStore
from personal_handlers import CALLBACK_PREFIX, on_personal_callback, on_personal_menu, on_personal_message
from personal_handlers import on_start as on_personal_start
from personal_runtime import CALLBACK_PATH, PersonalCallbackAccessFilter, PersonalRuntime, PersonalSettings
from settings import Settings, _parse_bool
from secondary_portal import SecondaryPortal, secondary_settings


def _configure_logging() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

def _allowed_updates() -> list[str]:
    return [Update.MESSAGE, Update.EDITED_MESSAGE, Update.MESSAGE_REACTION, Update.CALLBACK_QUERY]


def _build_application(
    settings: Settings, bitrix: BitrixClient | None, mirror: MirrorService | None, *,
    with_callbacks: bool, personal_config: PersonalSettings | None = None,
) -> Application:
    telegram_request = HTTPXRequest(
        proxy=settings.socks5_proxy_url,
        connect_timeout=settings.request_timeout_seconds,
        read_timeout=settings.request_timeout_seconds,
        write_timeout=settings.request_timeout_seconds,
        pool_timeout=settings.request_timeout_seconds,
    )

    builder = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .request(telegram_request)
        .get_updates_request(telegram_request)
        .rate_limiter(AIORateLimiter())
    )

    if with_callbacks:
        async def post_init(application: Application) -> None:
            logger = logging.getLogger("tg-bitrix-mirror")
            logger.info("Bot is starting")
            app_mirror: MirrorService = application.bot_data["mirror_service"]
            await app_mirror.start(application)

        async def post_shutdown(application: Application) -> None:
            logger = logging.getLogger("tg-bitrix-mirror")
            app_bitrix: BitrixClient = application.bot_data["bitrix_client"]
            app_mirror: MirrorService = application.bot_data["mirror_service"]
            await app_mirror.stop()
            await app_bitrix.close()
            logger.info("Bot is stopped")

        builder = builder.post_init(post_init).post_shutdown(post_shutdown)

    application = builder.build()
    application.bot_data["bitrix_client"] = bitrix
    application.bot_data["mirror_service"] = mirror

    if personal_config is not None:
        application.bot_data["personal_runtime"] = PersonalRuntime(personal_config, settings, application.bot)
        application.add_handler(CommandHandler("personal", on_personal_menu, filters=filters.ChatType.PRIVATE))
        application.add_handler(CallbackQueryHandler(on_personal_callback, pattern=f"^{CALLBACK_PREFIX}"))
        application.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & (filters.TEXT | filters.ATTACHMENT) & ~filters.COMMAND,
            on_personal_message,
        ), group=-1)
    if mirror is None:
        application.add_handler(CommandHandler("start", on_personal_menu, filters=filters.ChatType.PRIVATE))
        return application
    application.add_handler(CommandHandler("start", on_personal_start if personal_config else cmd_start))
    application.add_handler(CommandHandler("whereami", cmd_whereami))
    application.add_handler(CommandHandler("connect", cmd_connect))
    application.add_handler(CommandHandler("disconnect", cmd_disconnect))
    application.add_handler(CommandHandler("clear", cmd_clear))
    application.add_handler(CallbackQueryHandler(on_admin_callback, pattern=r"^admin:"))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_private_admin_message))
    application.add_handler(MessageHandler(filters.ALL & ~filters.UpdateType.EDITED_MESSAGE & ~filters.COMMAND, on_message))
    application.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE & ~filters.COMMAND, on_edited_message))
    application.add_handler(MessageReactionHandler(on_message_reaction))
    return application


def _build_http_app(settings: Settings, application: Application, mirror: MirrorService | None) -> FastAPI:
    app = FastAPI()
    if (personal := application.bot_data.get("personal_runtime")) is not None:
        app.add_api_route(CALLBACK_PATH, personal.oauth_callback, methods=["GET"], include_in_schema=False)

    @app.get("/health")
    async def health() -> dict[str, object]:
        webhook_status = application.bot_data.get("telegram_webhook_status", {})
        return {
            "ok": True,
            "telegram_webhook_enabled": settings.telegram_webhook_enabled,
            "bitrix_webhook_bridge_enabled": settings.bitrix_webhook_bridge_enabled,
            "forwarding_enabled": mirror.is_forwarding_enabled() if mirror is not None else False,
            "telegram_webhook_status": webhook_status,
        }

    legacy_routes = APIRouter()

    def _verify_internal_secret(request: Request) -> None:
        expected_secret = settings.mirror_internal_webhook_secret or ""
        if not expected_secret:
            raise HTTPException(status_code=503, detail="Internal webhook secret is not configured")
        provided_secret = request.headers.get("X-Internal-Webhook-Secret", "")
        if expected_secret != provided_secret:
            raise HTTPException(status_code=403, detail="Forbidden")

    @legacy_routes.get("/internal/bitrix/events")
    async def bitrix_event_status(request: Request) -> dict:
        _verify_internal_secret(request)
        status = await mirror.event_status()
        secondary = application.bot_data.get("secondary_portal")
        if secondary is not None:
            status["secondary"] = await secondary.status()
        return status

    @legacy_routes.get("/internal/forwarding")
    async def forwarding_status(request: Request) -> dict[str, object]:
        _verify_internal_secret(request)
        return {"ok": True, "forwarding_enabled": mirror.is_forwarding_enabled()}

    @legacy_routes.post("/internal/forwarding")
    async def set_forwarding(request: Request) -> dict[str, object]:
        _verify_internal_secret(request)
        payload = await request.json()
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="enabled must be a boolean")
        current = await mirror.set_forwarding_enabled(enabled)
        return {"ok": True, "forwarding_enabled": current}

    @legacy_routes.post(settings.mirror_internal_event_path)
    async def bitrix_event_bridge(request: Request) -> dict[str, object]:
        if settings.bitrix_event_mode == "fetch":
            raise HTTPException(status_code=409, detail="Bitrix events are consumed by the fetch inbox")
        if not settings.bitrix_webhook_bridge_enabled:
            raise HTTPException(status_code=404, detail="Bitrix webhook bridge is disabled")

        _verify_internal_secret(request)

        payload = await request.json()
        dialog_id = str(payload.get("dialog_id") or "").strip()
        if not dialog_id:
            raise HTTPException(status_code=400, detail="dialog_id is required")

        event_name = str(payload.get("event") or "bitrix-webhook").strip() or "bitrix-webhook"

        message_id_raw = payload.get("message_id")
        message_id: int | None = int(message_id_raw) if isinstance(message_id_raw, (int, float)) else None
        reply_id_raw = payload.get("reply_id")
        reply_id: int | None = int(reply_id_raw) if isinstance(reply_id_raw, (int, float)) else None

        accepted = await mirror.schedule_bitrix_dialog_sync(
            dialog_id, trigger=event_name, message_id=message_id, reply_id=reply_id,
        )
        return {"ok": True, "accepted": accepted}

    if mirror is not None:
        app.include_router(legacy_routes)

    @app.post(settings.telegram_webhook_path)
    async def telegram_webhook(request: Request) -> dict[str, object]:
        if not settings.telegram_webhook_enabled:
            raise HTTPException(status_code=404, detail="Telegram webhook is disabled")

        expected_secret = settings.telegram_webhook_secret or ""
        provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if expected_secret != provided_secret:
            raise HTTPException(status_code=403, detail="Forbidden")

        payload = await request.json()
        update = Update.de_json(payload, application.bot)
        if update is not None:
            secondary = application.bot_data.get("secondary_portal")
            if secondary is not None and not secondary.ready:
                chat = update.effective_chat
                if chat is not None and chat.id == secondary.mapping.tg_chat_id:
                    raise HTTPException(status_code=503, detail="Secondary Bitrix portal is starting")
            await application.process_update(update)
        return {"ok": True}

    return app


async def _verify_telegram_webhook(application: Application, settings: Settings) -> dict[str, object]:
    expected_url = (settings.telegram_webhook_public_url or "").rstrip("/") + settings.telegram_webhook_path
    info = await application.bot.get_webhook_info()
    status = {
        "expected_url": expected_url,
        "actual_url": info.url,
        "pending_update_count": info.pending_update_count,
        "last_error_date": info.last_error_date,
        "last_error_message": info.last_error_message,
        "max_connections": info.max_connections,
        "ip_address": info.ip_address,
        "has_custom_certificate": info.has_custom_certificate,
    }
    application.bot_data["telegram_webhook_status"] = status

    if info.url != expected_url:
        message = f"Telegram webhook URL mismatch: expected {expected_url}, got {info.url or '<empty>'}"
        if settings.telegram_webhook_strict_verify:
            raise RuntimeError(message)
        logging.getLogger("tg-bitrix-mirror").warning(message)
    return status


async def _run_combined_runtime(
    settings: Settings, bitrix: BitrixClient | None, mirror: MirrorService | None, secondary: SecondaryPortal | None = None,
    *, personal_config: PersonalSettings | None = None,
) -> None:
    logger = logging.getLogger("tg-bitrix-mirror")
    application = _build_application(settings, bitrix, mirror, with_callbacks=False, personal_config=personal_config)
    personal = application.bot_data.get("personal_runtime")
    if secondary is not None:
        application.bot_data["secondary_portal"] = secondary
    web_app = _build_http_app(settings, application, mirror)
    log_level = os.getenv("UVICORN_LOG_LEVEL", os.getenv("LOG_LEVEL", "info")).lower()
    if personal is not None and log_level == "trace":
        # Uvicorn trace middleware logs the query string even without access logs.
        log_level = "debug"
    server = uvicorn.Server(
        uvicorn.Config(
            web_app,
            host=settings.mirror_http_host,
            port=settings.mirror_http_port,
            log_level=log_level,
            access_log=personal is None,
        )
    )

    webhook_registered = False
    try:
        await application.initialize()
        await application.start()
        if mirror is not None:
            await mirror.start(application)
        if personal is not None:
            await personal.start()
        if secondary is not None:
            secondary.start(application)
        logger.info(
            "Combined runtime started. host=%s port=%s bitrix_bridge=%s telegram_webhook=%s",
            settings.mirror_http_host,
            settings.mirror_http_port,
            settings.bitrix_webhook_bridge_enabled,
            settings.telegram_webhook_enabled,
        )

        if settings.telegram_webhook_enabled:
            assert settings.telegram_webhook_public_url is not None
            assert settings.telegram_webhook_secret is not None
            await application.bot.set_webhook(
                url=settings.telegram_webhook_public_url.rstrip("/") + settings.telegram_webhook_path,
                allowed_updates=_allowed_updates(),
                secret_token=settings.telegram_webhook_secret,
                drop_pending_updates=settings.telegram_webhook_drop_pending_updates,
            )
            webhook_registered = True
            status = await _verify_telegram_webhook(application, settings)
            logger.info(
                "Telegram webhook enabled at %s%s pending_updates=%s ip=%s",
                settings.telegram_webhook_public_url.rstrip("/"),
                settings.telegram_webhook_path,
                status["pending_update_count"],
                status["ip_address"] or "-",
            )
        else:
            if application.updater is None:
                raise RuntimeError("python-telegram-bot updater is not available for polling mode")
            await application.updater.start_polling(
                allowed_updates=_allowed_updates(),
                drop_pending_updates=settings.telegram_webhook_drop_pending_updates,
            )
            logger.info("Telegram polling started inside combined runtime")

        access_logger = logging.getLogger("uvicorn.access")
        callback_filter = PersonalCallbackAccessFilter()
        access_logger.addFilter(callback_filter)
        try:
            await server.serve()
        finally:
            access_logger.removeFilter(callback_filter)
    finally:
        if webhook_registered:
            with contextlib.suppress(Exception):
                await application.bot.delete_webhook(drop_pending_updates=False)
        elif application.updater is not None and application.updater.running:
            with contextlib.suppress(Exception):
                await application.updater.stop()

        if secondary is not None:
            with contextlib.suppress(Exception):
                await secondary.stop()
        if mirror is not None:
            with contextlib.suppress(Exception):
                await mirror.stop()
        with contextlib.suppress(Exception):
            await application.stop()
        if personal is not None:
            with contextlib.suppress(Exception):
                await personal.stop()
        with contextlib.suppress(Exception):
            await application.shutdown()
        if bitrix is not None:
            with contextlib.suppress(Exception):
                await bitrix.close()
        logger.info("Combined runtime stopped")


def main() -> None:
    load_dotenv()
    _configure_logging()

    personal_config = PersonalSettings.from_env()
    personal_only = _parse_bool("PERSONAL_ONLY", "false")
    if personal_only and personal_config is None:
        raise ValueError("PERSONAL_ONLY requires personal OAuth configuration")
    settings = Settings.from_env(personal_only=personal_only) if personal_only else Settings.from_env()
    if personal_config is not None:
        # PTB debug logs can contain complete Telegram updates and bot API payloads.
        logging.getLogger("telegram").setLevel(logging.WARNING)
    if personal_only:
        asyncio.run(_run_combined_runtime(settings, None, None, personal_config=personal_config))
        return
    bitrix = BitrixClient(settings)
    state_store = MirrorStateStore(settings.mirror_state_db_path)
    other_settings = secondary_settings(settings)
    mirror = MirrorService(
        settings, bitrix, state_store,
        excluded_telegram_chat_id=other_settings.chat_mappings[0].tg_chat_id if other_settings else None,
    )
    secondary = SecondaryPortal(other_settings, mirror) if other_settings else None

    logger = logging.getLogger("tg-bitrix-mirror")
    logger.info(
        "Starting bot. chat_mappings=%s proxy=%s tg_to_bitrix=%s bitrix_to_tg=%s tg_webhook=%s bitrix_bridge=%s",
        [(m.tg_chat_id, m.bitrix_dialog_id) for m in settings.chat_mappings],
        settings.socks5_proxy_url,
        settings.sync_telegram_to_bitrix,
        settings.sync_bitrix_to_telegram,
        settings.telegram_webhook_enabled,
        settings.bitrix_webhook_bridge_enabled,
    )

    if (secondary is not None or personal_config is not None or settings.telegram_webhook_enabled
            or settings.bitrix_webhook_bridge_enabled or settings.bitrix_event_mode == "fetch"):
        asyncio.run(_run_combined_runtime(settings, bitrix, mirror, secondary, personal_config=personal_config))
        return

    application = _build_application(settings, bitrix, mirror, with_callbacks=True)
    logger.info("Starting legacy polling runtime")
    application.run_polling(
        allowed_updates=_allowed_updates(),
        drop_pending_updates=settings.telegram_webhook_drop_pending_updates,
    )


if __name__ == "__main__":
    main()

