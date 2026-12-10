from __future__ import annotations

import html
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery

from bot import keyboards, texts, ui
from bot.config import Settings
from bot.db import BANNED, Database

router = Router(name="users")
log = logging.getLogger("panel.users")

PAGE_SIZE = 8


def _who(row) -> str:
    name = row["full_name"] or row["username"] or str(row["user_id"])
    return html.escape(name)


def _status_ru(status: str) -> str:
    return texts.ACCESS_STATUS_RU.get(status, status)


def _pages(total: int) -> int:
    return max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)


def _page_of(data: str, prefix: str) -> int:
    try:
        return max(1, int(data[len(prefix):]))
    except (ValueError, TypeError):
        return 1


async def _notify(bot: Bot, user_id: int, text: str) -> bool:
    """Tells the person what happened. False when they blocked the bot."""
    try:
        await bot.send_message(user_id, text)
        return True
    except (TelegramBadRequest, TelegramForbiddenError):
        return False


async def _render_list(message, db: Database, page: int) -> None:
    total = await db.count_users()
    if total == 0:
        await ui.show(message, texts.USERS_EMPTY, keyboards.back_menu())
        return

    pages = _pages(total)
    page = min(max(1, page), pages)
    rows = await db.list_users(limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    await ui.show(
        message,
        texts.USERS_LIST.format(
            total=total, banned=await db.banned_count(), page=page, pages=pages
        ),
        keyboards.user_list(rows, page, pages),
    )


async def _render_card(message, db: Database, user_id: int, page: int) -> bool:
    row = await db.user_row(user_id)
    if row is None:
        return False
    await ui.show(
        message,
        texts.USERS_CARD.format(
            who=_who(row),
            user_id=row["user_id"],
            status=_status_ru(row["status"]),
        ),
        keyboards.user_card(int(row["user_id"]), row["status"], page),
    )
    return True


async def _deny(call: CallbackQuery, is_admin: bool) -> bool:
    if is_admin:
        return False
    await call.answer(texts.USERS_ADMIN_ONLY, show_alert=True)
    return True


@router.callback_query(F.data == "menu:users")
async def users_menu(call: CallbackQuery, db: Database, is_admin: bool) -> None:
    if await _deny(call, is_admin):
        return
    await _render_list(call.message, db, 1)
    await call.answer()


@router.callback_query(F.data.startswith("users:page:"))
async def users_page(call: CallbackQuery, db: Database, is_admin: bool) -> None:
    if await _deny(call, is_admin):
        return
    page = _page_of(call.data, "users:page:")
    await _render_list(call.message, db, page)
    await call.answer()


@router.callback_query(F.data == "users:noop")
async def users_noop(call: CallbackQuery) -> None:
    # The "1/3" label is a button because every row needs a callback, but it
    # must answer or the client spins forever.
    await call.answer()


@router.callback_query(F.data.startswith("users:card:"))
async def users_card(call: CallbackQuery, db: Database, is_admin: bool) -> None:
    if await _deny(call, is_admin):
        return
    user_id = _page_of(call.data, "users:card:")
    if not await _render_card(call.message, db, user_id, 1):
        await call.answer(texts.USERS_NOT_FOUND, show_alert=True)
        return
    await call.answer()


@router.callback_query(F.data.startswith("users:kick:"))
async def users_kick(
    call: CallbackQuery, db: Database, bot: Bot, settings: Settings, is_admin: bool
) -> None:
    if await _deny(call, is_admin):
        return

    user_id = _page_of(call.data, "users:kick:")
    if await _guard(call, db, settings, is_admin, user_id, admin_id=call.from_user.id):
        return

    row = await db.user_row(user_id)
    await db.revoke_access(user_id)
    delivered = await _notify(bot, user_id, texts.USER_KICKED_NOTICE)
    await ui.show(
        call.message,
        texts.USERS_KICKED.format(who=_who(row) if row else str(user_id)),
        keyboards.user_card(user_id, "none"),
    )
    await call.answer(
        texts.USERS_KICKED_TOAST if delivered else texts.USERS_KICKED_NO_NOTIFY
    )


@router.callback_query(F.data.startswith("users:ban:"))
async def users_ban(
    call: CallbackQuery, db: Database, bot: Bot, settings: Settings, is_admin: bool
) -> None:
    if await _deny(call, is_admin):
        return

    user_id = _page_of(call.data, "users:ban:")
    if await _guard(call, db, settings, is_admin, user_id, admin_id=call.from_user.id):
        return

    row = await db.user_row(user_id)
    await db.ban_user(user_id, by=call.from_user.id)
    delivered = await _notify(bot, user_id, texts.USER_BANNED_NOTICE)
    await ui.show(
        call.message,
        texts.USERS_BANNED.format(who=_who(row) if row else str(user_id)),
        keyboards.user_card(user_id, BANNED),
    )
    await call.answer(
        texts.USERS_BANNED_TOAST if delivered else texts.USERS_BANNED_NO_NOTIFY
    )


@router.callback_query(F.data.startswith("users:unban:"))
async def users_unban(
    call: CallbackQuery, db: Database, bot: Bot, settings: Settings, is_admin: bool
) -> None:
    if await _deny(call, is_admin):
        return

    user_id = _page_of(call.data, "users:unban:")
    if await _guard(call, db, settings, is_admin, user_id, admin_id=call.from_user.id):
        return

    row = await db.user_row(user_id)
    await db.unban_user(user_id)
    await ui.show(
        call.message,
        texts.USERS_UNBANNED.format(who=_who(row) if row else str(user_id)),
        keyboards.user_card(user_id, "none"),
    )
    await call.answer(texts.USERS_UNBANNED_TOAST)


async def _guard(
    call: CallbackQuery,
    db: Database,
    settings: Settings,
    is_admin: bool,
    user_id: int,
    admin_id: int,
) -> bool:
    """Shared refusal path: self, other admins, unknown ids. True = stop."""
    if user_id == admin_id:
        await call.answer(texts.USERS_SELF, show_alert=True)
        return True
    if settings.admin_ids and user_id in settings.admin_ids:
        await call.answer(texts.USERS_ADMIN_TARGET, show_alert=True)
        return True
    if await db.user_row(user_id) is None:
        await call.answer(texts.USERS_NOT_FOUND, show_alert=True)
        return True
    return False
