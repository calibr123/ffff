"""Rebuilds the access table from whatever survived a wiped deploy.

The panel keeps its state in WORK_DIR/panel.db. A host without a persistent
volume hands the container a blank disk, so the database is recreated by the
schema and every join request disappears. The rows themselves are gone, but the
evidence is not:

  * an older copy of panel.db (another machine, a volume snapshot, a container
    that still runs, a manual copy);
  * the admin chat with the bot — the request cards carry the id, the name and
    the @username, and the decision cards carry the verdict. A Telegram Desktop
    export (Settings -> Advanced -> Export chat history, JSON) is enough.

Every source is merged into the live database. Nothing is ever overwritten
unless --overwrite is passed, so running the tool twice is harmless.

Usage:
    python tools/restore_access.py --from-db ../old/panel.db
    python tools/restore_access.py --from-export Telegram/result.json
    python tools/restore_access.py --from-export result.json --from-db panel.db --dry-run
    python tools/restore_access.py --ids 123456789,987654321 --status approved

Run it while the bot is stopped: SQLite takes one writer, and the bot commits
on every update.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
PERCENT = "percent"
BANNED = "banned"
KNOWN = (PENDING, APPROVED, REJECTED, PERCENT, BANNED)

# The panel prints a Telegram deep link and the raw id next to the name
# (`_handle()` in handlers/access.py), so both the rendered text and the
# text_entities of an export carry what is needed.
ID_LINK = re.compile(r"tg://user\?id=(\d{5,})")
ID_CODE = re.compile(r"<code>(\d{5,})</code>")
USERNAME = re.compile(r"@([A-Za-z0-9_]{4,32})")

SCHEMA = """
CREATE TABLE IF NOT EXISTS access (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT NOT NULL DEFAULT '',
    full_name  TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'pending',
    requested  INTEGER NOT NULL,
    decided    INTEGER NOT NULL DEFAULT 0,
    decided_by INTEGER NOT NULL DEFAULT 0,
    note       TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS audience (
    user_id   INTEGER PRIMARY KEY,
    username  TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    seen      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_access_status ON access(status, requested DESC);
"""


# Sources -------------------------------------------------------------------


def from_database(path: Path) -> list[dict[str, Any]]:
    """Reads the access table of any panel.db copy."""
    if not path.exists():
        raise SystemExit(f"no such database: {path}")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        has = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access'"
        ).fetchone()
        if not has:
            raise SystemExit(f"{path} has no access table")
        rows = []
        for row in con.execute("SELECT * FROM access ORDER BY requested"):
            rows.append(
                {
                    "user_id": int(row["user_id"]),
                    "username": row["username"] or "",
                    "full_name": row["full_name"] or "",
                    "status": row["status"] if row["status"] in KNOWN else PENDING,
                    "requested": int(row["requested"] or 0),
                    "decided": int(row["decided"] or 0),
                    "decided_by": int(row["decided_by"] or 0),
                    "note": row["note"] or "",
                    "source": f"db:{path.name}",
                }
            )
        return rows
    finally:
        con.close()


def _message_text(message: dict[str, Any]) -> str:
    text = message.get("text")
    if isinstance(text, str):
        return text
    parts: list[str] = []
    for chunk in text or []:
        if isinstance(chunk, str):
            parts.append(chunk)
        elif isinstance(chunk, dict):
            parts.append(str(chunk.get("text") or ""))
    return "".join(parts)


def _message_id(message: dict[str, Any]) -> int | None:
    raw = str(message.get("date_unixtime") or "").strip()
    if raw.isdigit():
        return int(raw)
    stamp = message.get("date")
    if isinstance(stamp, str) and stamp:
        try:
            moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    return None


def _verdict(text: str) -> str:
    """Maps the wording of a decision card back to a status."""
    lowered = text.lower()
    if "под проценты" in lowered:
        return PERCENT
    if "отклон" in lowered:
        return REJECTED
    if "забанен" in lowered or "бан ·" in lowered:
        return BANNED
    if "принят" in lowered or "открыт" in lowered:
        return APPROVED
    return PENDING


def from_export(path: Path) -> list[dict[str, Any]]:
    """Reads a Telegram Desktop JSON export of the admin chat with the bot."""
    if not path.exists():
        raise SystemExit(f"no such export: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    chats = payload.get("chats", {}).get("list") if isinstance(payload, dict) else None
    if chats is None:
        chats = [payload] if isinstance(payload, dict) else []
    if not chats:
        raise SystemExit(f"{path} holds no chats")

    found: dict[int, dict[str, Any]] = {}
    for chat in chats:
        for message in chat.get("messages") or []:
            if message.get("type") not in (None, "message"):
                continue
            text = _message_text(message)
            if "аявк" not in text:
                continue

            ids = set(ID_LINK.findall(text)) | set(ID_CODE.findall(text))
            for entity in message.get("text_entities") or []:
                href = str(entity.get("href") or "")
                if "tg://user?id=" in href:
                    ids.add(href.split("id=", 1)[1])
                if entity.get("type") == "code" and str(entity.get("text", "")).isdigit():
                    ids.add(str(entity.get("text")))
            if not ids:
                continue

            when = _message_id(message) or int(time.time())
            decision = "разобрал" in text or "решение" in text
            status = _verdict(text) if decision else PENDING
            name_match = re.search(r"<a [^>]*>([^<]+)</a>", text)
            names = [name_match.group(1)] if name_match else []
            for entity in message.get("text_entities") or []:
                if entity.get("type") in ("text_link", "link") and "tg://user" not in str(
                    entity.get("href", "")
                ):
                    continue
                if entity.get("type") == "text_link" and entity.get("text"):
                    names.append(str(entity["text"]))
            username_match = USERNAME.search(text)

            for raw_id in ids:
                user_id = int(raw_id)
                record = found.get(user_id)
                if record is None:
                    record = {
                        "user_id": user_id,
                        "username": username_match.group(1) if username_match else "",
                        "full_name": names[0] if names else "",
                        "status": status,
                        "requested": when,
                        "decided": when if decision else 0,
                        "decided_by": 0,
                        "note": "",
                        "source": f"export:{path.name}",
                    }
                    found[user_id] = record
                    continue
                # The request card is older than the decision card: keep the
                # earliest timestamp and let a decision win over a pending row.
                record["requested"] = min(record["requested"], when)
                if decision:
                    record["status"] = status
                    record["decided"] = when
                if not record["username"] and username_match:
                    record["username"] = username_match.group(1)
                if not record["full_name"] and names:
                    record["full_name"] = names[0]
    return sorted(found.values(), key=lambda row: row["requested"])


def from_ids(raw: str, status: str) -> list[dict[str, Any]]:
    rows = []
    now = int(time.time())
    for chunk in re.split(r"[,\s;]+", raw.strip()):
        if not chunk:
            continue
        if not chunk.isdigit():
            raise SystemExit(f"not a user id: {chunk}")
        rows.append(
            {
                "user_id": int(chunk),
                "username": "",
                "full_name": "",
                "status": status,
                "requested": now,
                "decided": now if status != PENDING else 0,
                "decided_by": 0,
                "note": "restored by hand",
                "source": "ids",
            }
        )
    return rows


# Merge ---------------------------------------------------------------------


def merge(
    target: Path,
    records: Iterable[dict[str, Any]],
    *,
    overwrite: bool = False,
    audience: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    stats = {"inserted": 0, "updated": 0, "kept": 0, "audience": 0}
    con = sqlite3.connect(target)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(SCHEMA)
        for record in records:
            user_id = int(record["user_id"])
            exists = con.execute(
                "SELECT * FROM access WHERE user_id = ?", (user_id,)
            ).fetchone()

            if exists is None:
                if not dry_run:
                    con.execute(
                        "INSERT INTO access(user_id, username, full_name, status, "
                        "requested, decided, decided_by, note) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            user_id,
                            record["username"],
                            record["full_name"],
                            record["status"],
                            record["requested"],
                            record.get("decided", 0),
                            record.get("decided_by", 0),
                            record.get("note", ""),
                        ),
                    )
                stats["inserted"] += 1
            elif overwrite:
                if not dry_run:
                    con.execute(
                        "UPDATE access SET username = ?, full_name = ?, status = ?, "
                        "requested = ?, decided = ?, decided_by = ?, note = ? "
                        "WHERE user_id = ?",
                        (
                            record["username"] or exists["username"],
                            record["full_name"] or exists["full_name"],
                            record["status"],
                            record["requested"] or exists["requested"],
                            record.get("decided", 0),
                            record.get("decided_by", 0),
                            record.get("note", ""),
                            user_id,
                        ),
                    )
                stats["updated"] += 1
            else:
                # The live row is newer than the evidence: leave it alone.
                stats["kept"] += 1

            if audience and not dry_run:
                con.execute(
                    "INSERT INTO audience(user_id, username, full_name, seen) "
                    "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                    "username = excluded.username, full_name = excluded.full_name",
                    (
                        user_id,
                        record["username"],
                        record["full_name"],
                        int(record["requested"] or time.time()),
                    ),
                )
                stats["audience"] += 1
        if not dry_run:
            con.commit()
    finally:
        con.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Restore panel access rows from a database copy, a Telegram "
        "export or a list of ids."
    )
    parser.add_argument("--db", default="data/panel.db", help="live panel.db to write into")
    parser.add_argument("--from-db", action="append", default=[], help="panel.db copy to read")
    parser.add_argument(
        "--from-export", action="append", default=[], help="Telegram Desktop result.json"
    )
    parser.add_argument("--ids", default="", help="comma separated user ids without evidence")
    parser.add_argument(
        "--status",
        default=PENDING,
        choices=KNOWN,
        help="status for ids from --ids (default: pending)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace live rows instead of keeping them",
    )
    parser.add_argument(
        "--audience",
        action="store_true",
        help="also add everyone to the broadcast audience",
    )
    parser.add_argument("--dry-run", action="store_true", help="read only, print the plan")
    args = parser.parse_args(argv)

    target = Path(args.db).expanduser()
    records: list[dict[str, Any]] = []
    for raw in args.from_db:
        records.extend(from_database(Path(raw).expanduser()))
    for raw in args.from_export:
        records.extend(from_export(Path(raw).expanduser()))
    if args.ids:
        records.extend(from_ids(args.ids, args.status))

    if not records:
        print("nothing to restore: pass --from-db, --from-export or --ids")
        return 2

    stats = merge(
        target,
        records,
        overwrite=args.overwrite,
        audience=args.audience,
        dry_run=args.dry_run,
    )

    print(f"target   {target}")
    print(f"records  {len(records)}")
    print(f"inserted {stats['inserted']}")
    print(f"updated  {stats['updated']}")
    print(f"kept     {stats['kept']}")
    if args.audience:
        print(f"audience {stats['audience']}")
    if args.dry_run:
        print("dry run: nothing written")

    con = sqlite3.connect(target)
    try:
        for status in KNOWN:
            count = con.execute(
                "SELECT COUNT(*) FROM access WHERE status = ?", (status,)
            ).fetchone()[0]
            if count:
                print(f"  {status:9} {count}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
