from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("panel.backup")

# Tables that hold the things a wipe actually destroys. `settings` alone is not
# enough to tell an empty install from a destroyed one.
COUNTED = ("access", "audience", "builds", "logs")


def _counts(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    try:
        db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        out: dict[str, int] = {}
        for table in COUNTED:
            try:
                out[table] = int(
                    db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            except sqlite3.Error:
                continue
        return out
    finally:
        db.close()


def people(path: Path) -> int:
    """Rows that represent a human the panel knows about."""
    counts = _counts(path)
    return counts.get("access", 0) + counts.get("audience", 0)


def total(path: Path) -> int:
    return sum(_counts(path).values())


def newest(backups_dir: Path) -> Path | None:
    if not backups_dir.exists():
        return None
    snapshots = sorted(backups_dir.glob("panel-*.db"), key=lambda p: p.name)
    return snapshots[-1] if snapshots else None


def prune(backups_dir: Path, keep: int = 30) -> int:
    if keep <= 0 or not backups_dir.exists():
        return 0
    snapshots = sorted(backups_dir.glob("panel-*.db"), key=lambda p: p.name)
    stale = snapshots[:-keep]
    for path in stale:
        path.unlink(missing_ok=True)
    return len(stale)


def snapshot(db_path: Path, backups_dir: Path, keep: int = 30, tag: str = "auto") -> Path | None:
    """Copies the live database into backups/ through the SQLite backup API.

    The API takes a consistent copy while the bot keeps writing in WAL/journal
    mode, so the snapshot is never a half-written file. Returns None when the
    database does not exist yet or holds nothing worth keeping.
    """
    if not db_path.exists():
        return None
    try:
        src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        log.warning("backup skipped: cannot open %s (%s)", db_path, exc)
        return None

    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backups_dir / f"panel-{stamp}-{tag}.db"
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as exc:
        log.warning("backup failed: %s", exc)
        target.unlink(missing_ok=True)
        return None
    finally:
        src.close()

    removed = prune(backups_dir, keep)
    log.info(
        "backup: %s (%d rows, %d old snapshots pruned)",
        target.name,
        total(target),
        removed,
    )
    return target


def restore_if_empty(db_path: Path, backups_dir: Path) -> Path | None:
    """Puts the newest snapshot back when the live database lost its people.

    A deploy without a persistent volume hands the bot a blank filesystem, so
    panel.db is either missing or freshly created by the schema. Both cases are
    indistinguishable from a first run — unless a snapshot exists. This runs
    before the bot connects, so a wiped install comes back with its join
    requests instead of an empty panel.
    """
    latest = newest(backups_dir)
    if latest is None:
        return None

    broken: Path | None = None
    if db_path.exists():
        live = people(db_path)
        if live > 0:
            return None
        saved = people(latest)
        if saved == 0:
            return None
        # Keep the broken file for inspection instead of deleting evidence.
        broken = db_path.with_suffix(db_path.suffix + ".wiped")
        try:
            shutil.move(str(db_path), str(broken))
        except OSError:
            broken = None
    else:
        saved = people(latest)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(latest, db_path)
    log.warning(
        "database was empty — restored %s (%d people) into %s",
        latest.name,
        saved,
        db_path,
    )
    if broken is not None:
        log.warning("previous empty database kept as %s", broken.name)
    return latest
