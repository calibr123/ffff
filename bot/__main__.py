from __future__ import annotations

import asyncio
import html
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent, FSInputFile
from aiohttp import web

from bot import handlers, preflight, texts
from bot.config import ConfigError, load_settings
from bot.db import Database
from bot.middleware import AccessMiddleware
from bot.services import backup, netcheck, tunnel
from bot.services.server import CollectorServer

log = logging.getLogger("panel")


async def _ship_snapshot(bot: Bot, settings, snapshot, tag: str) -> None:
    """Puts the snapshot into every admin chat: the copy a wiped disk cannot take.

    The local backups/ folder lives inside WORK_DIR, so a host without a
    persistent volume erases it together with panel.db. Telegram keeps it.
    """
    caption = (
        "🗄 <b>Бэкап панели</b>\n"
        f"<i>{tag}</i>\n"
        "\n"
        "<blockquote>заявки, сборки, логи — всё внутри\n"
        "файл не удаляй: с него восстанавливается панель</blockquote>"
    )
    for admin_id in settings.admin_ids:
        try:
            await bot.send_document(
                admin_id,
                FSInputFile(snapshot, filename=snapshot.name),
                caption=caption,
            )
        except Exception as exc:  # noqa: BLE001 - one admin must not stop the rest
            log.warning("snapshot to %s failed: %s", admin_id, exc)


async def _warn_endpoint(bot: Bot, settings) -> None:
    """Tells the admins at boot when the address every build embeds is dead.

    Without this the failure is silent in the way that matters: builds keep
    being made, payloads keep running, and nothing ever reaches the chat.
    """
    endpoint = tunnel.current_url() or settings.c2_public_url
    if not endpoint:
        log.warning("C2_PUBLIC_URL is empty — every build would ship without an address")
        return

    verdict = await netcheck.check(endpoint)
    if not verdict["issue"]:
        log.info("c2 %s answers /health, builds will deliver", endpoint)
        return

    log.error("c2 %s is unusable: %s", endpoint, verdict["issue"])
    text = (
        "🌐 <b>C2 не отвечает</b>\n"
        "<i>новые сборки ничего не пришлют</i>\n"
        "\n"
        "<blockquote>"
        f"🔗 <code>{html.escape(endpoint)}</code>\n"
        f"⚠️ {html.escape(verdict['issue'])}"
        "</blockquote>\n"
        "\n"
        "🔍 подробнее — /c2\n"
        "🔁 поднять тоннель заново — /tunnel"
    )
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception as exc:  # noqa: BLE001 - an unreachable admin is fine
            log.warning("c2 warning to %s failed: %s", admin_id, exc)


async def _backup_loop(settings, bot: Bot) -> None:
    """Periodic panel.db snapshots; the interval comes from BACKUP_HOURS."""
    interval = max(settings.backup_hours, 0.0) * 3600
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        snapshot = await asyncio.to_thread(
            backup.snapshot,
            settings.db_path,
            settings.backups_dir,
            settings.backup_keep,
            "auto",
        )
        if snapshot is not None and settings.backup_telegram:
            await _ship_snapshot(bot, settings, snapshot, "по расписанию")


async def on_error(event: ErrorEvent) -> bool:
    """Last line of defence: a failed update answers instead of spinning forever."""
    log.exception("update failed: %s", event.exception)

    update = event.update
    reason = html.escape(str(event.exception)[:200])

    try:
        if update.callback_query is not None:
            await update.callback_query.answer(
                f"{texts.ERROR_HEAD}: {reason}", show_alert=True
            )
        elif update.message is not None:
            await update.message.answer(
                "<b>⚠️ Ошибка</b>\n"
                "\n"
                f"<blockquote><code>{reason}</code></blockquote>\n"
                "\n"
                "🔁 попробуй ещё раз или жми /start"
            )
    except Exception:  # noqa: BLE001 - never let the reporter throw
        pass

    return True


def _check() -> int:
    """`python -m bot --check` — the same report without a running panel."""
    report = preflight.check()
    print(preflight.summary(report))
    return 0 if report.ok else 1


async def _serve_diagnostics(reason: str) -> None:
    """Keeps the container alive so the reason is readable.

    A platform that sees the process exit reports "container not found" and
    hides the traceback; serving the reason on the routed port means the
    dashboard health check, a browser, and the log all show the same sentence.
    """
    report = preflight.check()
    for line in preflight.summary(report).splitlines():
        log.error("%s", line)
    if reason:
        log.error("панель не стартовала: %s", reason)

    body = preflight.page(report, reason)

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=body, content_type="text/html", charset="utf-8")

    async def health(_: web.Request) -> web.Response:
        # 200 on purpose: an unhealthy probe makes some platforms restart the
        # container in a loop, hiding the page that explains why.
        return web.json_response({"ok": False, "problems": report.problems})

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/health", health)])

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "0.0.0.0", preflight.port())
        await site.start()
        log.error("диагностика на :%s — исправь переменные и перезапусти", preflight.port())
    except OSError as exc:
        log.error("порт %s занят (%s) — диагностика только в логе", preflight.port(), exc)

    while True:
        await asyncio.sleep(3600)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if "--check" in sys.argv[1:]:
        raise SystemExit(_check())

    try:
        settings = load_settings()
    except (ConfigError, SystemExit, OSError, ValueError) as exc:
        # Nothing to log to yet: the file lands inside WORK_DIR, which may be
        # the part that is broken. The diagnostic page carries the reason.
        log.error("старт отменён: %s", exc)
        await _serve_diagnostics(str(exc))
        return

    # The panel is started hidden by start.ps1, so stdout is a void: keep a real
    # file next to the database or every crash is invisible.
    from logging.handlers import RotatingFileHandler

    try:
        handler = RotatingFileHandler(
            settings.work_dir / "panel.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("panel.log недоступен (%s) — живу только на stdout", exc)
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        logging.getLogger().addHandler(handler)

    # A host without a persistent volume starts every deploy on a blank disk.
    # Put the newest snapshot back before the bot opens the database, so the
    # join requests survive the redeploy that used to erase them.
    restored = backup.restore_if_empty(settings.db_path, settings.backups_dir)
    if restored is not None:
        log.warning("restored access/builds/logs from %s", restored.name)

    db = Database(settings.db_path)
    try:
        await db.connect()
    except (OSError, ValueError) as exc:
        # A locked database (network volume) or an unreadable file used to
        # exit the process, which reads as "container not found" on the host.
        log.error("база %s не открылась: %s", settings.db_path, exc)
        await _serve_diagnostics(f"база не открылась: {exc}")
        return
    await asyncio.to_thread(
        backup.snapshot,
        settings.db_path,
        settings.backups_dir,
        settings.backup_keep,
        "boot",
    )

    try:
        bot = Bot(
            token=settings.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
            session=(
                AiohttpSession(api=TelegramAPIServer.from_base(settings.bot_api_base))
                if settings.bot_api_base
                else None
            ),
        )
    except Exception as exc:  # noqa: BLE001 - aiogram validates the token here
        log.error("токен отвергнут: %s", exc)
        await _serve_diagnostics(f"токен отвергнут: {exc}")
        return
    if settings.bot_api_base:
        log.info(
            "Bot API: local server %s, documents up to %d MB ship whole",
            settings.bot_api_base,
            settings.upload_limit_mb,
        )
    dispatcher = Dispatcher(storage=MemoryStorage())

    access = AccessMiddleware(settings)
    dispatcher.message.outer_middleware(access)
    dispatcher.callback_query.outer_middleware(access)

    for router in (
        handlers.access.router,
        handlers.start.router,
        handlers.branding.router,
        handlers.build.router,
        handlers.merge.router,
        handlers.logs.router,
        handlers.mm.router,
        handlers.users.router,
        handlers.tunnel.router,
        handlers.fallback.router,
    ):
        dispatcher.include_router(router)

    dispatcher["db"] = db
    dispatcher["settings"] = settings
    dispatcher.errors.register(on_error)

    if not settings.admin_ids:
        log.warning("ADMIN_IDS is empty — nobody can approve join requests")
    if settings.open_access:
        log.warning("OPEN_ACCESS is on — the join-request gate is disabled")

    # The address gets baked into every exe; a dead one means silence, not an
    # error, so it is checked once at boot and reported loudly.
    await _warn_endpoint(bot, settings)

    # One round-trip that proves the token and the outbound path before the
    # polling loop hides a failure inside a traceback.
    try:
        me = await bot.get_me()
        log.info("вошёл как @%s (%s)", me.username, me.id)
    except Exception as exc:  # noqa: BLE001 - Unauthorized, DNS, proxy, timeout
        log.error("Telegram не принял токен: %s", exc)
        await _serve_diagnostics(f"Telegram не принял токен: {exc}")
        return

    collector = CollectorServer(settings, db, bot)
    try:
        await collector.start()
    except OSError as exc:
        # Port taken by an older instance: the panel still runs, only log intake is dead.
        log.error(
            "collector could not bind %s:%s (%s) — panel runs, but /report and /upload "
            "will not arrive until the port is free",
            settings.server_host,
            settings.server_port,
            exc,
        )

    backup_task = asyncio.create_task(_backup_loop(settings, bot), name="backup")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Открыть панель"),
                    BotCommand(command="menu", description="Меню"),
                ]
            )
        except TelegramBadRequest as exc:
            # A token without the command scope still polls; only the hint dies.
            log.warning("set_my_commands refused: %s", exc.message)
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            db=db,
            settings=settings,
        )
    finally:
        backup_task.cancel()
        await asyncio.to_thread(
            backup.snapshot,
            settings.db_path,
            settings.backups_dir,
            settings.backup_keep,
            "shutdown",
        )
        await collector.stop()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    # SystemExit is deliberately not caught: `--check` reports through the exit
    # code, and a platform that runs the check reads it.
