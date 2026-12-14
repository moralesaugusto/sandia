"""The DNS query log, kept in SQLite.

Unbound writes its query log to its own file (settings.dns_log_path); Sandia
reads what was added since the last read every few seconds and stores the
parsed queries in a database of their own (data_dir/dns-queries.db), so the
main database is never held up by them. The read position (file and offset)
is stored with the queries, so nothing is read twice or skipped across
restarts. Once the file is larger than the chosen size and fully read, Sandia
renames it to <name>.1 (replacing the previous one) and has Unbound reopen
its log; the rest of the old file is still read, by its inode.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .. import advanced
from ..config import Settings
from . import retention
from .ctrl import UnboundControlError, run_control
from .querylog import DnsQuery, Pending, parse_query_log

log = logging.getLogger(__name__)

DB_NAME = "dns-queries.db"
ROTATE_DEFAULT = 50  # MB
ROTATE_MAX = 2048  # MB; any whole number from 1 up to this
ROTATE_PRESETS = (10, 50, 100, 500, 1024, 2048)  # offered as suggestions
INGEST_EVERY = 5  # seconds
CHUNK = 8 * 2**20

_SCHEMA = """
create table if not exists queries (
    epoch integer not null,
    client text not null,
    name text not null,
    qtype text not null,
    rcode text not null,
    cached integer not null,
    seconds real not null,
    blocked_by text,
    action text,
    detected_by text
);
create index if not exists queries_epoch on queries (epoch);
create table if not exists position (id integer primary key check (id = 1), inode integer not null, offset integer not null);
"""
_COLUMNS = "epoch, client, name, qtype, rcode, cached, seconds, blocked_by, action, detected_by"

_lock = threading.Lock()  # one reader of the log file at a time
_pending: Pending = {}  # action lines whose reply line is in the next read


def db_path(settings: Settings) -> Path:
    return settings.data_dir / DB_NAME


def _connect(settings: Settings) -> sqlite3.Connection:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path(settings), timeout=30)
    db.execute("pragma journal_mode=wal")
    db.executescript(_SCHEMA)
    return db


def _store(db: sqlite3.Connection, queries: list[DnsQuery]) -> None:
    db.executemany(
        f"insert into queries ({_COLUMNS}) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (q.epoch, q.client, q.name, q.qtype, q.rcode, int(q.cached), q.seconds, q.blocked_by, q.action, q.detected_by)
            for q in queries
        ],
    )


def _read_from(db: sqlite3.Connection, handle, offset: int) -> int:
    """Stores the complete lines of handle after offset; returns the offset
    after the last complete line."""
    handle.seek(offset)
    while chunk := handle.read(CHUNK):
        end = chunk.rfind(b"\n") + 1
        if not end:
            if len(chunk) == CHUNK:  # a line longer than a chunk is not a query line
                offset += len(chunk)
                continue
            break
        if len(_pending) > 10_000:  # replies that never came (log-replies off)
            _pending.clear()
        _store(db, parse_query_log(chunk[:end].decode(errors="replace"), _pending))
        offset += end
        handle.seek(offset)
    return offset


def ingest(settings: Settings) -> str | None:
    """Reads what Unbound added to its log file into the database. Returns
    why the file cannot be read, or None."""
    path = settings.dns_log_path
    with _lock, closing(_connect(settings)) as db:
        row = db.execute("select inode, offset from position").fetchone()
        inode, offset = row if row else (0, 0)
        rotated = path.with_name(path.name + ".1")
        try:
            # The file read last was renamed: finish it before the new one.
            if inode and rotated.exists() and rotated.stat().st_ino == inode:
                with rotated.open("rb") as handle:
                    _read_from(db, handle, offset)
                inode, offset = 0, 0
            handle = path.open("rb")
        except FileNotFoundError:
            db.commit()
            return f"Unbound's log file {path} does not exist yet; it is created once query logging is applied."
        except OSError as exc:
            db.commit()
            return f"Unbound's log file cannot be read: {exc}"
        with handle:
            stat = os.fstat(handle.fileno())
            if stat.st_ino != inode or stat.st_size < offset:  # a new or truncated file
                offset = 0
            offset = _read_from(db, handle, offset)
        db.execute("insert or replace into position (id, inode, offset) values (1, ?, ?)", (stat.st_ino, offset))
        db.commit()
    return None


def load(settings: Settings, since: float | None = None, until: float | None = None) -> list[DnsQuery]:
    """The newest stored queries (at most the advanced setting's number) in
    the retention period and since/until, oldest first."""
    oldest = time.time() - retention.get(settings) * 86400
    if since is not None:
        oldest = max(oldest, since)
    sql = f"select {_COLUMNS} from queries where epoch >= ?"
    args: list = [int(oldest)]
    if until is not None:
        sql += " and epoch <= ?"
        args.append(int(until))
    sql += " order by epoch desc, rowid desc limit ?"
    args.append(advanced.get(settings).dns_log_lines)
    with closing(_connect(settings)) as db:
        rows = db.execute(sql, args).fetchall()
    queries = []
    for epoch, client, name, qtype, rcode, cached, seconds, blocked_by, action, detected_by in reversed(rows):
        moment = time.localtime(epoch)
        queries.append(
            DnsQuery(
                timestamp=f"{time.strftime('%b', moment)} {moment.tm_mday:2d} {time.strftime('%H:%M:%S', moment)}",
                client=client,
                name=name,
                qtype=qtype,
                rcode=rcode,
                cached=bool(cached),
                seconds=seconds,
                blocked_by=blocked_by,
                action=action,
                epoch=epoch,
                detected_by=detected_by,
            )
        )
    return queries


def load_dns_queries(
    settings: Settings, since: float | None = None, until: float | None = None
) -> tuple[list[DnsQuery], str | None]:
    """(stored queries oldest first, why the log file cannot be read or None),
    after reading in what Unbound logged since the last read."""
    unavailable = ingest(settings)
    return load(settings, since, until), unavailable


def clear(settings: Settings) -> None:
    """Deletes every stored query. The log file is read first, so what is
    in it now is not stored again later."""
    ingest(settings)
    with closing(_connect(settings)) as db:
        db.execute("delete from queries")
        db.commit()
        db.execute("vacuum")


def prune(settings: Settings) -> None:
    """Deletes queries older than the retention period, in small batches so
    readers are not held up."""
    oldest = int(time.time() - retention.get(settings) * 86400)
    with closing(_connect(settings)) as db:
        while db.execute(
            "delete from queries where rowid in (select rowid from queries where epoch < ? limit 5000)", (oldest,)
        ).rowcount:
            db.commit()
        db.commit()


def size(settings: Settings) -> dict:
    """Stored queries, database size and log file size, for the settings page."""
    with closing(_connect(settings)) as db:
        rows = db.execute("select count(*) from queries").fetchone()[0]
    files = [db_path(settings), db_path(settings).with_name(DB_NAME + "-wal")]
    try:
        log_bytes = settings.dns_log_path.stat().st_size
    except OSError:
        log_bytes = None
    return {
        "rows": rows,
        "db_bytes": sum(p.stat().st_size for p in files if p.exists()),
        "log_bytes": log_bytes,
    }


def _rotate_path(settings: Settings) -> Path:
    return settings.data_dir / "dns-log-rotate"


def rotate_mb(settings: Settings) -> int:
    try:
        mb = int(_rotate_path(settings).read_text())
    except (OSError, ValueError):
        return ROTATE_DEFAULT
    return mb if 1 <= mb <= ROTATE_MAX else ROTATE_DEFAULT


def save_rotate_mb(settings: Settings, mb: int) -> None:
    _rotate_path(settings).parent.mkdir(parents=True, exist_ok=True)
    _rotate_path(settings).write_text(str(mb))


async def rotate_if_due(settings: Settings) -> bool:
    """Renames a log file larger than the chosen size to <name>.1 and has
    Unbound reopen its log. If Unbound cannot be told, the rename is undone
    (Unbound would go on writing to the renamed file)."""
    path = settings.dns_log_path
    try:
        if path.stat().st_size < rotate_mb(settings) * 2**20:
            return False
    except FileNotFoundError:
        return False
    rotated = path.with_name(path.name + ".1")
    os.replace(path, rotated)
    try:
        await run_control(settings, "log_reopen")
    except UnboundControlError:
        os.replace(rotated, path)
        raise
    return True


async def ingest_forever(settings: Settings) -> None:
    """Background task: read the log in, rotate it, drop expired queries."""
    while True:
        try:
            await asyncio.to_thread(ingest, settings)
            if await rotate_if_due(settings):
                await asyncio.to_thread(ingest, settings)
            await asyncio.to_thread(prune, settings)
        except (OSError, sqlite3.Error, UnboundControlError) as exc:
            log.warning("DNS query log: %s", exc)
        await asyncio.sleep(INGEST_EVERY)
