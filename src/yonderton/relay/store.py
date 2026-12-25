"""SQLite storage for a relay: postcards with monotonically increasing sequence numbers.

Safe to share between threads and between processes (WAL journal, busy timeout and
BEGIN IMMEDIATE write transactions), which is what lets every app on one computer use
the same local relay file at once.
"""

from __future__ import annotations

import contextlib
import secrets
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS postcards (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    coord TEXT NOT NULL,
    sender TEXT NOT NULL,
    ts INTEGER NOT NULL,
    exp INTEGER NOT NULL,
    envelope TEXT NOT NULL,
    received INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_postcards_coord_seq ON postcards (coord, seq);
CREATE INDEX IF NOT EXISTS idx_postcards_exp ON postcards (exp);
"""


class DuplicatePostcard(Exception):
    pass


class MailboxFull(Exception):
    pass


# Refuse new postcards before the disk is really full, so that the database keeps working.
MIN_FREE_BYTES = 32 * 1024 * 1024


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False, isolation_level=None)
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=30000")
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA secure_delete=ON")  # expired mail is overwritten, not only forgotten
            self._conn.executescript(_SCHEMA)
            self._conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('instance', ?)", (secrets.token_hex(8),))
            (self.instance_id,) = self._conn.execute("SELECT v FROM meta WHERE k = 'instance'").fetchone()

    def has_room(self) -> bool:
        """False when the disk is nearly full. Space of deleted postcards inside the file counts as free."""
        if self.path == ":memory:":
            return True
        try:
            free = shutil.disk_usage(Path(self.path).parent).free
        except OSError:
            return True
        if free >= MIN_FREE_BYTES:
            return True
        with self._lock:
            (pages,) = self._conn.execute("PRAGMA freelist_count").fetchone()
            (size,) = self._conn.execute("PRAGMA page_size").fetchone()
        return free + pages * size >= MIN_FREE_BYTES

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    # Postcards -------------------------------------------------------------------------
    def insert_postcard(
        self,
        *,
        id: str,
        coord: str,
        sender: str,
        ts: int,
        exp: int,
        envelope_json: str,
        now: int,
        max_per_mailbox: int,
    ) -> int:
        with self._write() as conn:
            (count,) = conn.execute(
                "SELECT COUNT(*) FROM postcards WHERE coord = ? AND exp > ?", (coord, now)
            ).fetchone()
            if count >= max_per_mailbox:
                raise MailboxFull(coord)
            try:
                cur = conn.execute(
                    "INSERT INTO postcards (id, coord, sender, ts, exp, envelope, received) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (id, coord, sender, ts, exp, envelope_json, now),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicatePostcard(id) from exc
            return int(cur.lastrowid)

    def fetch_postcards(self, coord: str, since: int, limit: int, now: int) -> tuple[list[tuple[int, str]], bool]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, envelope FROM postcards WHERE coord = ? AND seq > ? AND exp > ? ORDER BY seq LIMIT ?",
                (coord, since, now, limit + 1),
            ).fetchall()
        return [(int(seq), env) for seq, env in rows[:limit]], len(rows) > limit

    # Mailboxes whose owner uses this file directly (only the local relay marks them).
    def mark_resident(self, coord: str) -> None:
        if not self.is_resident(coord):
            with self._write() as conn:
                conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES (?, '1')", (f"resident:{coord}",))

    def is_resident(self, coord: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM meta WHERE k = ?", (f"resident:{coord}",)).fetchone()
        return row is not None

    def purge_expired(self, now: int) -> int:
        with self._write() as conn:
            return conn.execute("DELETE FROM postcards WHERE exp <= ?", (now,)).rowcount

    def count_active(self, now: int) -> int:
        with self._lock:
            (count,) = self._conn.execute("SELECT COUNT(*) FROM postcards WHERE exp > ?", (now,)).fetchone()
        return int(count)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            with contextlib.suppress(Exception):  # interpreter shutdown
                conn.close()
