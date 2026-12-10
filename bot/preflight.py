"""Startup self-check: why the panel will not run.

A hosted panel has one failure mode that looks like nothing at all. The
process exits before the line that would explain it, the platform reports
"container not found", and the only visible symptom is a red toast in a
hosting dashboard. The build was fine, the deploy was fine, and the reason —
a missing ``BOT_TOKEN``, a short ``API_SECRET``, a ``PORT`` that is not a
number — never reaches a human.

This module answers the question without a running panel:

    python -m bot --check

It reads the environment directly instead of through ``Settings``, so it still
works when ``load_settings()`` is the thing that failed.
"""

from __future__ import annotations

import html
import os
import re
import socket
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Telegram hands out ``<digits>:<secret>``. The secret half is base64url-ish and
# long; a token pasted with a stray quote or a newline fails here instead of
# failing inside aiogram with a message nobody reads.
TOKEN_RE = re.compile(r"^\d{8,12}:[A-Za-z0-9_-]{30,}$")


@dataclass
class Report:
    """Everything the panel needs, split into fatal and worth-knowing."""

    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def problem(self, text: str) -> None:
        self.problems.append(text)

    def note(self, text: str) -> None:
        self.notes.append(text)


def root_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def port() -> int:
    """The port the platform routed to us, or the local default."""
    raw = (os.environ.get("SERVER_PORT") or os.environ.get("PORT") or "8080").strip()
    try:
        value = int(raw)
    except ValueError:
        return 8080
    return value if 0 < value < 65536 else 8080


def work_dir() -> Path:
    root = root_dir()
    value = Path(os.environ.get("WORK_DIR", root / "data")).expanduser()
    return value if value.is_absolute() else (root / value).resolve()


def _write_probe(directory: Path) -> str:
    probe = directory / ".write-probe"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"ok")
        probe.unlink()
        return ""
    except OSError as exc:
        return str(exc)


def _db_note(path: Path, report: Report) -> None:
    if not path.exists():
        report.note(f"базы ещё нет — {path.name} будет создана на старте")
        return
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            people = con.execute("SELECT COUNT(*) FROM access").fetchone()[0]
            builds = con.execute("SELECT COUNT(*) FROM builds").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as exc:
        report.problem(
            f"{path} не читается как база панели ({exc}) — "
            "снапшот из чата админов кладётся вместо неё"
        )
        return
    report.note(f"база: {people} заявок, {builds} сборок")


def _bind_note(report: Report) -> None:
    host = os.environ.get("SERVER_HOST", "0.0.0.0")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port()))
        except OSError as exc:
            report.note(
                f"порт {port()} занят ({exc.strerror or exc}) — "
                "второй экземпляр панели или чужой процесс"
            )
            return
    report.note(f"порт {port()} свободен")


def check() -> Report:
    report = Report()
    root = root_dir()

    # `.env` is how a local install carries its values; a hosted deploy sets
    # them in the dashboard. Loading it here keeps --check honest in both.
    from bot.config import _load_env

    _load_env(root / ".env")

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        report.problem("BOT_TOKEN не задан — панель не подключится к Telegram")
    elif not TOKEN_RE.match(token):
        report.problem(
            "BOT_TOKEN не похож на токен: нужно `123456789:AA...` — "
            "цифры, двоеточие, 30+ символов без кавычек и пробелов"
        )

    secret = os.environ.get("API_SECRET", "").strip()
    if not secret:
        report.problem(
            "API_SECRET не задан — payload не сможет отправить ни /report, ни /upload"
        )
    elif len(secret) < 16:
        report.problem(
            f"API_SECRET короче 16 символов (сейчас {len(secret)}) — панель такой не примет"
        )

    admins = os.environ.get("ADMIN_IDS", "").strip()
    if not admins:
        report.problem(
            "ADMIN_IDS пустой — заявки некому подтверждать, "
            "а права админа получает любой, кто напишет боту"
        )
    elif not admins.replace(" ", "").replace(",", "").isdigit():
        report.problem(f"ADMIN_IDS содержит не только числа: {admins!r}")

    if not (os.environ.get("SERVER_PORT") or os.environ.get("PORT")):
        report.note("PORT/SERVER_PORT не задан — беру 8080")

    directory = work_dir()
    failure = _write_probe(directory)
    if failure:
        report.problem(
            f"WORK_DIR={directory} недоступен для записи ({failure}) — "
            "база, сборки и бэкапы некуда положить"
        )
    else:
        report.note(f"WORK_DIR: {directory}")
        _db_note(directory / "panel.db", report)

    for name, default in (
        ("GRABBER_EXE", "../stealer/build/Release/grabber.exe"),
        ("STUB_EXE", "./stub/build/Release/stub.exe"),
    ):
        value = Path(os.environ.get(name, default)).expanduser()
        target = value if value.is_absolute() else (root / value).resolve()
        if target.is_file():
            report.note(f"{name}: {target.name}")
            continue
        shipped = root / "payload" / target.name
        if shipped.is_file():
            report.note(f"{name}: {target.name} не собран — возьму {shipped}")
            continue
        report.problem(
            f"{name}={target} не найден и в payload/ тоже — сборка упадёт на «файл не найден»"
        )

    try:
        _bind_note(report)
    except OSError as exc:  # the probe itself is allowed to fail
        report.note(f"проверка порта не удалась: {exc}")

    return report


def summary(report: Report) -> str:
    """Plain text for the log and for `--check`."""
    lines = [
        f"panel preflight · python {sys.version.split()[0]} · {sys.platform}",
    ]
    if report.problems:
        lines.append(f"❌ проблем: {len(report.problems)}")
        lines += [f"   • {item}" for item in report.problems]
    else:
        lines.append("✅ запускаться можно")
    if report.notes:
        lines += [f"· {item}" for item in report.notes]
    return "\n".join(lines)


def page(report: Report, reason: str = "") -> str:
    """The page the degraded mode serves: the reason, in a browser."""
    rows = "".join(
        f"<li>{html.escape(item)}</li>" for item in report.problems
    ) or "<li>причина не определена</li>"
    extra = (
        f'<p class="reason">{html.escape(reason)}</p>' if reason else ""
    )
    notes = "".join(f"<li>{html.escape(item)}</li>" for item in report.notes)
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>панель не запустилась</title>
<style>
:root{{color-scheme:dark}}
body{{margin:0;padding:32px;background:#0b0f16;color:#e6edf3;
     font:15px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace}}
h1{{margin:0 0 4px;font-size:20px;color:#ff7b72}}
p.reason{{margin:0 0 20px;color:#8b949e;white-space:pre-wrap}}
section{{background:#111823;border:1px solid #1f2a37;border-radius:12px;
        padding:16px 20px;margin:0 0 16px}}
h2{{margin:0 0 10px;font-size:13px;letter-spacing:.08em;
   text-transform:uppercase;color:#8b949e}}
ul{{margin:0;padding-left:20px}} li{{margin:6px 0}}
.tag{{display:inline-block;padding:2px 8px;border-radius:999px;
     background:#2d1619;color:#ff7b72;font-size:12px}}
</style></head><body>
<h1>панель не запустилась</h1>
{extra}
<section><h2><span class="tag">fatal</span> что мешает старту</h2>
<ul>{rows}</ul></section>
<section><h2>состояние</h2><ul>{notes or '<li>—</li>'}</ul></section>
<section><h2>что делать</h2><ul>
<li>проверь переменные окружения на хостинге (BOT_TOKEN, API_SECRET, ADMIN_IDS)</li>
<li>исправь и перезапусти контейнер — страница обновится сама</li>
<li>полный отчёт: <code>python -m bot --check</code></li>
</ul></section>
</body></html>"""
