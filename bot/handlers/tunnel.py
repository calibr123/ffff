from __future__ import annotations

import html

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.config import Settings
from bot.services import netcheck, tunnel

router = Router(name="tunnel")


def _report(endpoint: str, verdict: dict) -> str:
    mark = "✅" if not verdict["issue"] else "⚠️"
    dns = "ок" if verdict["dns"] else "не резолвится"
    health = (
        f"/health · {verdict['status']}"
        if verdict["status"]
        else "/health · нет ответа"
    )
    lines = [
        f"{mark} <b>C2</b>",
        "",
        "<blockquote>",
        f"🔗 <code>{html.escape(endpoint or '—')}</code>",
        f"🌍 dns · {dns}",
        f"🩺 {health}",
        f"⏳ одноразовый · {'да' if verdict['quick'] else 'нет'}",
        "</blockquote>",
    ]
    if verdict["issue"]:
        lines += [
            "",
            f"⚠️ <b>{html.escape(verdict['issue'])}</b>",
            "",
            "<blockquote>"
            "📦 сборка вшивает этот адрес в exe навсегда\n"
            "🔁 /tunnel поднимет новый (одноразовый, умрёт с панелью)\n"
            "🏠 постоянный адрес — туннель с доменом или VPS: такой не меняется"
            "</blockquote>",
        ]
    else:
        lines += ["", "✅ можно собирать — адрес ответил"]
    return "\n".join(lines)


@router.message(Command("c2"))
async def handle_c2(message: Message, settings: Settings, is_admin: bool) -> None:
    """Diagnoses the address every new build embeds."""
    if not is_admin:
        await message.answer("Команда только для админов.")
        return

    endpoint = tunnel.current_url() or settings.c2_public_url
    verdict = await netcheck.check(endpoint)
    await message.answer(_report(endpoint, verdict))


@router.message(Command("tunnel"))
async def handle_tunnel(message: Message, settings: Settings, is_admin: bool) -> None:
    if not is_admin:
        await message.answer("Команда только для админов.")
        return

    status = await message.answer("Поднимаю тоннель, это до минуты…")
    try:
        url = await tunnel.start(settings.work_dir, settings.server_port)
    except RuntimeError as exc:
        await status.edit_text(f"⚠️ {exc}")
        return

    await status.edit_text(
        "🌐 <b>Тоннель поднят</b>\n"
        "\n"
        f"<code>{url}</code>\n"
        "\n"
        "<blockquote>"
        "⚠️ адрес живёт, пока живёт панель: после рестарта он сменится,\n"
        "а exe со старым адресом замолчит навсегда\n"
        "🛠 сборки, сделанные раньше, надо пересобрать"
        "</blockquote>\n"
        "\n"
        "🔍 проверка — /c2"
    )
