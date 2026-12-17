# SPDX-FileCopyrightText: 2026 Max Mehl <https://mehl.mx>
#
# SPDX-License-Identifier: Apache-2.0

"""Database retention helpers: purge old raw messages and logs, then reclaim disk space."""

import logging
from datetime import UTC, datetime
from pathlib import Path

from .models import EmailIn, EmailOut, Logs, db
from .utils import parse_older_than


def _cutoff(older_than: str) -> datetime:
    """Return the naive-UTC cutoff datetime (matches how DateTime columns are stored)."""
    return (datetime.now(UTC) - parse_older_than(older_than)).replace(tzinfo=None)


def purge_raw(older_than: str, dry: bool = False) -> tuple[int, int]:
    """Set `raw` to NULL on old incoming and outgoing emails, keeping all metadata.

    Args:
        older_than: Duration string (e.g. '90days').
        dry: If True, only count affected rows and change nothing.

    Returns:
        Tuple of (affected EmailIn rows, affected EmailOut rows).
    """
    cutoff = _cutoff(older_than)
    # (model, timestamp column) pairs; raw is deferred, so filter on IS NOT NULL explicitly
    counts: list[int] = []
    for model, ts_col in ((EmailIn, EmailIn.received_at), (EmailOut, EmailOut.sent_at)):
        query = model.query.filter((model.raw.is_not(None)) & (ts_col < cutoff))
        counts.append(query.count() if dry else query.update({"raw": None}))
    if not dry:
        db.session.commit()
    logging.info(
        "%sPurged raw content of %d incoming and %d outgoing email(s) older than %s",
        "[DRY] Would have " if dry else "",
        counts[0],
        counts[1],
        cutoff,
    )
    return counts[0], counts[1]


def purge_logs(older_than: str, dry: bool = False) -> int:
    """Delete log entries older than the given duration.

    Args:
        older_than: Duration string (e.g. '90days').
        dry: If True, only count affected rows and change nothing.

    Returns:
        Number of affected log rows.
    """
    cutoff = _cutoff(older_than)
    query = Logs.query.filter(Logs.timestamp < cutoff)
    count = query.count() if dry else query.delete()
    if not dry:
        db.session.commit()
    logging.info(
        "%sDeleted %d log entr(y/ies) older than %s",
        "[DRY] Would have " if dry else "",
        count,
        cutoff,
    )
    return count


def vacuum_db() -> None:
    """Run VACUUM on SQLite databases to give freed space back to the filesystem.

    Does nothing for other dialects. Logs the file size before and after for file databases.
    """
    # shortcut: VACUUM needs free disk space of roughly the DB size and locks the DB while
    # running; upgrade to incremental auto_vacuum if that becomes a problem
    engine = db.engine
    if engine.dialect.name != "sqlite":
        logging.info("Skipping VACUUM: not a SQLite database")
        return
    db.session.remove()  # release any open transaction/connection first
    path = Path(engine.url.database) if engine.url.database else None
    if path is not None and not path.is_file():
        path = None  # in-memory or non-existing file
    before = path.stat().st_size if path else None
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("VACUUM")
    if path and before is not None:
        logging.info("VACUUM done: %d -> %d bytes", before, path.stat().st_size)
    else:
        logging.info("VACUUM done")
