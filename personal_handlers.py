"""Private Telegram entry points for the personal mirror pilot."""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatType
from telegram.ext import ApplicationHandlerStop, ContextTypes

from handlers import cmd_start

logger = logging.getLogger(__name__)
CALLBACK_PREFIX = "pm:"
GROUP_PAGE_SIZE = 10
GROUP_DIALOG = re.compile(r"chat[1-9][0-9]{0,18}")
Context = ContextTypes.DEFAULT_TYPE


def _private_user(update: Update) -> int | None:
    chat, user = update.effective_chat, update.effective_user
    if chat is None or chat.type != ChatType.PRIVATE or user is None or user.is_bot or user.id != chat.id:
        return None
    return user.id


def confirmation_markup(pending) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "Подтвердить подключение", callback_data=f"{CALLBACK_PREFIX}confirm:{pending.confirmation_token}",
    )]])


def _generation_tag(link) -> str:
    return hashlib.blake2s(f"{link.id}:{link.enabled_at}".encode(), digest_size=8).hexdigest()


def _menu_markup(link) -> InlineKeyboardMarkup:
    if link is None:
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            "Войти через Битрикс", callback_data=f"{CALLBACK_PREFIX}begin",
        )]])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Групповые чаты", callback_data=f"{CALLBACK_PREFIX}groups:0")],
        [InlineKeyboardButton("Отключить Битрикс", callback_data=f"{CALLBACK_PREFIX}disconnect:{_generation_tag(link)}")],
    ])


async def _show_menu(send: Callable[..., Awaitable], link) -> None:
    status = "Битрикс24 подключён." if link else "Подключите Битрикс24 для доставки сообщений в Telegram."
    await send(status, reply_markup=_menu_markup(link))


async def on_start(update: Update, context: Context) -> None:
    if update.effective_chat is None or update.effective_chat.type != ChatType.PRIVATE:
        await cmd_start(update, context)
        return
    user_id = _private_user(update)
    if user_id is None or update.effective_message is None:
        return
    admin = await context.application.bot_data["mirror_service"].is_admin(user_id)
    if admin:
        await cmd_start(update, context)
    await on_personal_menu(update, context)


async def on_personal_menu(update: Update, context: Context) -> None:
    user_id, message = _private_user(update), update.effective_message
    if user_id is None or message is None:
        return
    runtime = context.application.bot_data["personal_runtime"]
    try:
        link = await runtime.store.active_link(user_id)
        await _show_menu(message.reply_text, link)
    except Exception:
        logger.warning("Could not display personal Bitrix menu")


async def _show_groups(query, runtime, link, page: int) -> None:
    groups = [
        group for group in await runtime.mirror.list_groups(link)
        if isinstance(group["dialog_id"], str) and GROUP_DIALOG.fullmatch(group["dialog_id"])
    ]
    page = min(page, max((len(groups) - 1) // GROUP_PAGE_SIZE, 0))
    start = page * GROUP_PAGE_SIZE
    tag = _generation_tag(link)
    buttons = []
    for group in groups[start:start + GROUP_PAGE_SIZE]:
        enabled = group["enabled"]
        action = "Выключить" if enabled else "Включить"
        label = f"{action} · {group['name'][:44]}"
        callback = f"{CALLBACK_PREFIX}g:{tag}:{int(not enabled)}:{group['dialog_id']}:{page}"
        buttons.append([InlineKeyboardButton(label, callback_data=callback)])
    pager = []
    if page:
        pager.append(InlineKeyboardButton("← Назад", callback_data=f"{CALLBACK_PREFIX}groups:{page - 1}"))
    if start + GROUP_PAGE_SIZE < len(groups):
        pager.append(InlineKeyboardButton("Дальше →", callback_data=f"{CALLBACK_PREFIX}groups:{page + 1}"))
    if pager:
        buttons.append(pager)
    buttons.append([InlineKeyboardButton("В меню", callback_data=f"{CALLBACK_PREFIX}menu")])
    text = "Групповые чаты" if groups else "В списке недавних диалогов пока нет групповых чатов."
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))


async def on_personal_callback(update: Update, context: Context) -> None:
    query, user_id = update.callback_query, _private_user(update)
    if query is None or user_id is None or not isinstance(query.message, Message):
        return
    if not isinstance(query.data, str) or not query.data.startswith(CALLBACK_PREFIX):
        return
    action, _, value = query.data[len(CALLBACK_PREFIX):].partition(":")
    if query.message.from_user is None or query.message.from_user.id != context.bot.id:
        return
    runtime = context.application.bot_data["personal_runtime"]
    try:
        await query.answer()
        async with runtime.locks[user_id]:
            link = await runtime.store.active_link(user_id)
            if action == "begin" and link is None:
                url = await runtime.auth.begin(user_id, message_thread_id=query.message.message_thread_id)
                await query.edit_message_text(
                    "Войдите в рабочий аккаунт и подтвердите подключение в Telegram.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Войти через Битрикс", url=url)],
                        [InlineKeyboardButton("В меню", callback_data=f"{CALLBACK_PREFIX}menu")],
                    ]),
                )
                return
            if action == "confirm" and value and ":" not in value:
                link = await runtime.confirm(user_id, value)
            elif action == "disconnect" and link is not None and value == _generation_tag(link):
                await runtime.disconnect(user_id)
                link = None
                await query.edit_message_text("Битрикс24 отключён.", reply_markup=_menu_markup(None))
                return
            elif action == "groups" and link is not None and _page_number(value):
                await _show_groups(query, runtime, link, int(value))
                return
            elif action == "g" and link is not None:
                group = value.split(":")
                if (
                    len(group) == 4 and group[0] == _generation_tag(link) and group[1] in {"0", "1"}
                    and GROUP_DIALOG.fullmatch(group[2]) and _page_number(group[3])
                ):
                    if not await runtime.mirror.set_group(link, group[2], group[1] == "1"):
                        await query.message.reply_text("Этот групповой чат недоступен.")
                    await _show_groups(query, runtime, link, int(group[3]))
                    return
            await _show_menu(query.edit_message_text, link)
    except Exception as exc:
        # Remote exceptions can include a URL, credentials or message content.
        error = getattr(exc, "code", "")
        logger.info("Personal Bitrix menu operation did not complete")
        text = {
            "link_conflict": "Этот аккаунт уже подключён. Сначала отключите прежнюю связь.",
        }.get(error, "Не удалось выполнить действие. Откройте /personal и попробуйте снова.")
        try:
            await query.message.reply_text(text)
        except Exception:
            logger.info("Could not deliver personal Bitrix menu feedback")


def _page_number(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{1,6}", value))


async def on_personal_message(update: Update, context: Context) -> None:
    user_id, message = _private_user(update), update.effective_message
    if user_id is None or message is None or not message.is_topic_message or message.message_thread_id is None:
        return
    runtime = context.application.bot_data["personal_runtime"]
    handled = False
    try:
        async with runtime.locks[user_id]:
            link = await runtime.store.active_link(user_id)
            if link is None or not await runtime.mirror.owns_topic(link, user_id, message.message_thread_id):
                return
            handled = True
            if update.edited_message:
                await runtime.mirror.edit_reply(link, message)
            else:
                await runtime.mirror.reply(link, message)
    except Exception:
        logger.info("Personal Bitrix message operation did not complete")
        if handled:
            try:
                await message.reply_text("Отправка не подтверждена. Проверьте переписку в Битрикс24.")
            except Exception:
                logger.info("Could not deliver personal Bitrix message feedback")
    if handled:
        raise ApplicationHandlerStop
