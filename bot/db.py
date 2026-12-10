from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Sequence

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS builds (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    created    INTEGER NOT NULL,
    exe_path   TEXT NOT NULL,
    config     TEXT NOT NULL,
    runs       INTEGER NOT NULL DEFAULT 0,
    owner      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS logs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id TEXT,
    event    TEXT NOT NULL,
    host     TEXT,
    user     TEXT,
    text     TEXT,
    ts       INTEGER NOT NULL,
    owner    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts DESC);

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

CREATE INDEX IF NOT EXISTS idx_access_status ON access(status, requested DESC);

CREATE TABLE IF NOT EXISTS audience (
    user_id   INTEGER PRIMARY KEY,
    username  TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    seen      INTEGER NOT NULL
);

-- Machines already caught as a VM or a sandbox. Kept so an old payload that
-- still sends only host+user is filtered after its first appearance.
CREATE TABLE IF NOT EXISTS junk_hosts (
    host   TEXT NOT NULL,
    user   TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    seen   INTEGER NOT NULL,
    hits   INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (host, user)
);
"""

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
# Approved with a cut: the worker keeps the panel, but every log his builds
# produce is routed to the admins and goes to whoever takes it first.
PERCENT = "percent"
# Banned: the row is kept on purpose so the decision survives a restart and
# /start keeps answering "забанен" instead of offering a fresh request.
BANNED = "banned"


class Database:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()

    async def _migrate(self) -> None:
        """Brings a panel.db written before per-user isolation up to date."""
        for table in ("builds", "logs"):
            cursor = await self.db.execute(f"PRAGMA table_info({table})")
            columns = {row["name"] for row in await cursor.fetchall()}
            await cursor.close()
            if "owner" not in columns:
                await self.db.execute(
                    f"ALTER TABLE {table} ADD COLUMN owner INTEGER NOT NULL DEFAULT 0"
                )

        cursor = await self.db.execute("PRAGMA table_info(logs)")
        log_columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        # Percent logs are owned by an admin but belong to a worker; the take
        # columns record who claimed the log first, so a second admin cannot
        # double-claim the same archive.
        for name, ddl in (
            ("percent", "INTEGER NOT NULL DEFAULT 0"),
            ("worker", "INTEGER NOT NULL DEFAULT 0"),
            ("taken_by", "INTEGER NOT NULL DEFAULT 0"),
            ("taken_at", "INTEGER NOT NULL DEFAULT 0"),
            ("ip", "TEXT NOT NULL DEFAULT ''"),
            ("held", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in log_columns:
                await self.db.execute(f"ALTER TABLE logs ADD COLUMN {name} {ddl}")

        await self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_logs_owner ON logs(owner, ts DESC)"
        )
        await self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_builds_owner ON builds(owner, created DESC)"
        )

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("database is not connected")
        return self._db

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        await self.db.execute(sql, params)
        await self.db.commit()

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        await cursor.close()
        return row

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        cursor = await self.db.execute(sql, params)
        rows = await cursor.fetchall()
        await cursor.close()
        return list(rows)

    # Settings ---------------------------------------------------------------

    async def get_setting(self, key: str, default: str = "") -> str:
        row = await self.fetchone("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    async def all_settings(self) -> dict[str, str]:
        rows = await self.fetchall("SELECT key, value FROM settings")
        return {row["key"]: row["value"] for row in rows}

    # Builds -----------------------------------------------------------------

    async def add_build(
        self, build_id: str, name: str, exe_path: Path, config: dict, owner: int
    ) -> None:
        await self.execute(
            "INSERT INTO builds(id, name, created, exe_path, config, owner) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (
                build_id,
                name,
                int(time.time()),
                str(exe_path),
                json.dumps(config, ensure_ascii=False),
                int(owner),
            ),
        )

    async def get_build(self, build_id: str) -> aiosqlite.Row | None:
        return await self.fetchone("SELECT * FROM builds WHERE id = ?", (build_id,))

    async def list_builds(self, owner: int, limit: int = 20) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM builds WHERE owner = ? ORDER BY created DESC LIMIT ?",
            (int(owner), limit),
        )

    async def bump_runs(self, build_id: str) -> None:
        await self.execute("UPDATE builds SET runs = runs + 1 WHERE id = ?", (build_id,))

    # Logs -------------------------------------------------------------------

    async def add_log(
        self,
        event: str,
        build_id: str = "",
        host: str = "",
        user: str = "",
        text: str = "",
        owner: int = 0,
        percent: bool = False,
        worker: int = 0,
        ip: str = "",
        held: bool = False,
    ) -> int:
        """Writes one log row and returns its id, so a card can point back at it."""
        cursor = await self.db.execute(
            "INSERT INTO logs(build_id, event, host, user, text, ts, owner, percent, worker, ip, held) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                build_id,
                event,
                host,
                user,
                text,
                int(time.time()),
                int(owner),
                1 if percent else 0,
                int(worker),
                ip or "",
                1 if held else 0,
            ),
        )
        await self.db.commit()
        log_id = int(cursor.lastrowid or 0)
        await cursor.close()
        return log_id

    async def count_logs(
        self,
        *,
        build_id: str = "",
        ip: str = "",
        event: str = "",
        host: str | None = None,
        user: str | None = None,
        since: int = 0,
    ) -> int:
        """Counts rows matching the given filters — the anti-flood probes live here."""
        clauses: list[str] = ["ts >= ?"]
        params: list[Any] = [int(since)]
        if build_id:
            clauses.append("build_id = ?")
            params.append(build_id)
        if event:
            clauses.append("event = ?")
            params.append(event)
        if ip:
            clauses.append("ip = ?")
            params.append(ip)
        if host is not None:
            clauses.append("host = ?")
            params.append(host)
        if user is not None:
            clauses.append("user = ?")
            params.append(user)

        row = await self.fetchone(
            f"SELECT COUNT(*) AS n FROM logs WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        return int(row["n"]) if row else 0

    async def last_start(
        self, build_id: str, host: str, user: str
    ) -> aiosqlite.Row | None:
        """The most recent start row of one machine, used to announce it later."""
        return await self.fetchone(
            "SELECT * FROM logs WHERE event = 'start' AND build_id = ? "
            "AND host = ? AND user = ? ORDER BY ts DESC LIMIT 1",
            (build_id, host, user),
        )

    async def recent_logs(self, owner: int, limit: int = 20) -> list[aiosqlite.Row]:
        # A held start has no data behind it yet: it must not appear in the
        # panel until an upload with real files releases it.
        return await self.fetchall(
            "SELECT * FROM logs WHERE owner = ? AND held = 0 ORDER BY ts DESC LIMIT ?",
            (int(owner), limit),
        )

    async def release_start(self, build_id: str, host: str, user: str) -> None:
        """Un-hides the start row of a machine once its upload landed."""
        await self.execute(
            "UPDATE logs SET held = 0 WHERE event = 'start' AND held = 1 "
            "AND build_id = ? AND host = ? AND user = ?",
            (build_id, host, user),
        )

    async def purge_held(self, max_age: int = 86400) -> None:
        """Drops starts that never produced data, so the panel stays clean."""
        await self.execute(
            "DELETE FROM logs WHERE held = 1 AND ts < ?",
            (int(time.time()) - max_age,),
        )

    async def get_log(self, log_id: int) -> aiosqlite.Row | None:
        return await self.fetchone("SELECT * FROM logs WHERE id = ?", (log_id,))

    async def take_log(self, log_id: int, admin: int) -> aiosqlite.Row | None:
        """Claims a percent log for one admin. None when it was already taken.

        The single UPDATE ... WHERE taken_by = 0 is the whole race guard: two
        admins pressing at the same instant cannot both win, and the winner gets
        the refreshed row back to message the worker.
        """
        cursor = await self.db.execute(
            "UPDATE logs SET taken_by = ?, taken_at = ? "
            "WHERE id = ? AND percent = 1 AND taken_by = 0",
            (int(admin), int(time.time()), int(log_id)),
        )
        await self.db.commit()
        claimed = cursor.rowcount == 1
        await cursor.close()
        if not claimed:
            return None
        return await self.get_log(log_id)

    async def stats(self, owner: int) -> dict[str, int]:
        builds = await self.fetchone(
            "SELECT COUNT(*) AS n FROM builds WHERE owner = ?", (int(owner),)
        )
        runs = await self.fetchone(
            "SELECT COUNT(*) AS n FROM logs WHERE event = 'start' AND held = 0 AND owner = ?",
            (int(owner),),
        )
        uploads = await self.fetchone(
            "SELECT COUNT(*) AS n FROM logs WHERE event = 'upload' AND owner = ?",
            (int(owner),),
        )
        return {
            "builds": builds["n"] if builds else 0,
            "runs": runs["n"] if runs else 0,
            "uploads": uploads["n"] if uploads else 0,
        }

    # Junk machines ----------------------------------------------------------

    async def junk_seen(self, host: str, user: str) -> str | None:
        """Reason this machine was already dropped, or None if it is new."""
        if not host and not user:
            return None
        row = await self.fetchone(
            "SELECT reason FROM junk_hosts WHERE host = ? AND user = ?",
            (host or "", user or ""),
        )
        return row["reason"] if row else None

    async def remember_junk(self, host: str, user: str, reason: str) -> None:
        """Learns a VM/sandbox host so later beacons from it never wake anyone."""
        if not host and not user:
            return
        await self.execute(
            "INSERT INTO junk_hosts(host, user, reason, seen, hits) VALUES(?, ?, ?, ?, 1) "
            "ON CONFLICT(host, user) DO UPDATE SET "
            "reason = excluded.reason, seen = excluded.seen, hits = hits + 1",
            (host or "", user or "", reason[:160], int(time.time())),
        )

    async def junk_hosts_count(self) -> int:
        row = await self.fetchone("SELECT COUNT(*) AS n FROM junk_hosts")
        return int(row["n"]) if row else 0

    # Access -----------------------------------------------------------------

    async def access_status(self, user_id: int) -> str | None:
        row = await self.fetchone(
            "SELECT status FROM access WHERE user_id = ?", (int(user_id),)
        )
        return row["status"] if row else None

    async def access_row(self, user_id: int) -> aiosqlite.Row | None:
        return await self.fetchone(
            "SELECT * FROM access WHERE user_id = ?", (int(user_id),)
        )

    async def request_access(
        self, user_id: int, username: str = "", full_name: str = ""
    ) -> str:
        """Files a join request, or re-opens a rejected one. Returns the status.

        An approved user calling this stays approved — a repeated /start must
        never knock someone back out of the panel.
        """
        user_id = int(user_id)
        current = await self.access_status(user_id)
        if current == BANNED:
            # A ban outranks a new request: /start must not reopen the door.
            return BANNED
        if current in (APPROVED, PERCENT):
            await self.execute(
                "UPDATE access SET username = ?, full_name = ? WHERE user_id = ?",
                (username, full_name, user_id),
            )
            return current

        await self.execute(
            "INSERT INTO access(user_id, username, full_name, status, requested, decided, decided_by) "
            "VALUES(?, ?, ?, ?, ?, 0, 0) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "  username = excluded.username,"
            "  full_name = excluded.full_name,"
            "  status = excluded.status,"
            "  requested = excluded.requested,"
            "  decided = 0,"
            "  decided_by = 0,"
            "  note = ''",
            (user_id, username, full_name, PENDING, int(time.time())),
        )
        return PENDING

    async def set_access(
        self, user_id: int, status: str, by: int = 0, note: str = ""
    ) -> None:
        if status not in (PENDING, APPROVED, REJECTED, PERCENT, BANNED):
            raise ValueError(f"unknown access status: {status}")
        await self.execute(
            "UPDATE access SET status = ?, decided = ?, decided_by = ?, note = ? "
            "WHERE user_id = ?",
            (status, int(time.time()), int(by), note, int(user_id)),
        )

    async def list_access(
        self, status: str = PENDING, limit: int = 20, offset: int = 0
    ) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM access WHERE status = ? ORDER BY requested DESC LIMIT ? OFFSET ?",
            (status, limit, max(0, int(offset))),
        )

    async def pending_count(self) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) AS n FROM access WHERE status = ?", (PENDING,)
        )
        return row["n"] if row else 0

    async def count_access(self, status: str) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) AS n FROM access WHERE status = ?", (status,)
        )
        return row["n"] if row else 0

    async def broadcast_targets(self) -> list[int]:
        """Everyone the bot has ever seen — the real broadcast audience.

        Three sources, because a person can reach the bot without ever filing a
        request: `audience` (written on every update), `access` (a filed request)
        and the owner column of builds/logs. Admins are added by the caller.
        """
        rows = await self.fetchall(
            "SELECT user_id FROM ("
            "  SELECT user_id FROM audience "
            "  UNION SELECT user_id FROM access "
            "  UNION SELECT owner FROM builds WHERE owner != 0 "
            "  UNION SELECT owner FROM logs WHERE owner != 0"
            ") WHERE user_id NOT IN (SELECT user_id FROM access WHERE status = ?)",
            (BANNED,),
        )
        return [int(row["user_id"]) for row in rows]

    async def touch_user(self, user_id: int, username: str = "", full_name: str = "") -> None:
        """Records that this person is reachable, whatever their access status.

        Called on every update: an admin never creates a request row, so without
        this a broadcast to "everyone" would only ever see the approved users.
        """
        await self.execute(
            "INSERT INTO audience(user_id, username, full_name, seen) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "  username = excluded.username,"
            "  full_name = excluded.full_name,"
            "  seen = excluded.seen",
            (int(user_id), username, full_name, int(time.time())),
        )

    # Users (admin panel) ----------------------------------------------------

    # Everyone the bot has ever seen, joined with their access row. The UNION
    # covers a user who filed a request but never got written to `audience`
    # (old database, or a request filed straight from a callback).
    _USER_SELECT = """
        SELECT ids.user_id AS user_id,
               COALESCE(NULLIF(a.username, ''), au.username, '') AS username,
               COALESCE(NULLIF(a.full_name, ''), au.full_name, '') AS full_name,
               COALESCE(a.status, 'none') AS status,
               COALESCE(au.seen, a.requested, 0) AS seen
        FROM (SELECT user_id FROM audience UNION SELECT user_id FROM access) AS ids
        LEFT JOIN access a ON a.user_id = ids.user_id
        LEFT JOIN audience au ON au.user_id = ids.user_id
    """

    async def count_users(self) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) AS n FROM (SELECT user_id FROM audience "
            "UNION SELECT user_id FROM access)"
        )
        return row["n"] if row else 0

    async def list_users(self, limit: int = 8, offset: int = 0) -> list[aiosqlite.Row]:
        """Banned and pending first: an admin opens this page to act, not to browse."""
        return await self.fetchall(
            self._USER_SELECT
            + " ORDER BY CASE COALESCE(a.status, 'none')"
            "   WHEN 'banned' THEN 0"
            "   WHEN 'pending' THEN 1"
            "   WHEN 'approved' THEN 2"
            "   WHEN 'percent' THEN 3"
            "   WHEN 'rejected' THEN 4"
            "   ELSE 5 END,"
            " COALESCE(au.seen, a.requested, 0) DESC"
            " LIMIT ? OFFSET ?",
            (int(limit), int(offset)),
        )

    async def user_row(self, user_id: int) -> aiosqlite.Row | None:
        return await self.fetchone(
            self._USER_SELECT + " WHERE ids.user_id = ?", (int(user_id),)
        )

    async def revoke_access(self, user_id: int) -> None:
        """Kick: the access row is dropped, the presence record stays.

        The person keeps being a broadcast target, but /start drops back to the
        intro and the next request has to be approved again.
        """
        await self.execute("DELETE FROM access WHERE user_id = ?", (int(user_id),))

    async def ban_user(self, user_id: int, by: int = 0) -> None:
        """Ban: a row is created when there is none, so a ban needs no request."""
        await self.execute(
            "INSERT INTO access(user_id, username, full_name, status, requested, "
            "decided, decided_by) VALUES(?, '', '', ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "  status = excluded.status,"
            "  decided = excluded.decided,"
            "  decided_by = excluded.decided_by",
            (int(user_id), BANNED, int(time.time()), int(time.time()), int(by)),
        )

    async def unban_user(self, user_id: int) -> None:
        """Unban returns the person to a clean slate: no row, intro screen again."""
        await self.execute("DELETE FROM access WHERE user_id = ?", (int(user_id),))

    async def banned_count(self) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) AS n FROM access WHERE status = ?", (BANNED,)
        )
        return row["n"] if row else 0

