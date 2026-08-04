"""Durable SQLite state for Ghost Deck (stdlib sqlite3, WAL).

The store is the single durable writer for slots, acknowledgements, and
normalized status. Every reconcile/ack/release mutation runs in exactly one
``BEGIN IMMEDIATE`` transaction opened via :meth:`DeckStore.write`, and the
monotonic snapshot revision is bumped inside that same transaction — only
when real state changed.

Schema invariants enforced at the database level:

- at most one *active* (unreleased) session per slot,
- at most one active session per handle,
- slots are >= 1 and ``unread`` is a strict boolean.

Migrations are a small ordered list keyed off ``PRAGMA user_version``; no
framework. Connection initialization (the WAL switch plus migrations) is
serialized across concurrent opens by a blocking ``flock`` on a sidecar
lock file, because SQLite's busy handler does not cover the journal-mode
transition; each migration additionally runs under ``BEGIN IMMEDIATE``
with the version rechecked inside the transaction. In production the
database lives outside ``~/.hermes`` (see :func:`default_state_path`);
tests inject temporary paths.

The database's parent directory is Deck-owned private state: a directory
:meth:`DeckStore.open` creates is born ``0700``; a pre-existing directory
must already be owner-private or the open is refused with an actionable
``PermissionError``. Deck never chmods a directory it did not create —
mutating a caller-supplied parent such as ``/tmp`` or ``$HOME`` would be
dangerous. The database file itself is created (or tightened) to ``0600``
before SQLite touches it; the WAL/SHM sidecars inherit that mode, and the
private directory covers them regardless.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import NamedTuple, cast

from .domain import DeckStatus, RegistryHealth, SessionRow

_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE sessions (
            uid               TEXT PRIMARY KEY,
            handle            TEXT NOT NULL,
            cursor_session_id TEXT,
            latest_run_id     TEXT NOT NULL,
            repo              TEXT,
            repo_url          TEXT,
            runtime           TEXT,
            agents_ui_url     TEXT,
            status            TEXT NOT NULL,
            source_status     TEXT NOT NULL,
            source_updated_at REAL,
            slot              INTEGER NOT NULL CHECK (slot >= 1),
            unread            INTEGER NOT NULL CHECK (unread IN (0, 1)),
            first_seen_at     REAL NOT NULL,
            updated_at        REAL NOT NULL,
            terminal_at       REAL,
            acked_at          REAL,
            released_at       REAL
        )
        """,
        """
        CREATE UNIQUE INDEX sessions_active_slot
            ON sessions (slot) WHERE released_at IS NULL
        """,
        """
        CREATE UNIQUE INDEX sessions_active_handle
            ON sessions (handle) WHERE released_at IS NULL
        """,
        """
        CREATE INDEX sessions_dispatch_history
            ON sessions (handle, latest_run_id)
        """,
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """
        INSERT INTO meta (key, value) VALUES
            ('revision', '0'),
            ('registry_health', 'missing'),
            ('flagged_handles', '[]')
        """,
    ),
)

_SESSION_COLUMNS = (
    "uid",
    "handle",
    "cursor_session_id",
    "latest_run_id",
    "repo",
    "repo_url",
    "runtime",
    "agents_ui_url",
    "status",
    "source_status",
    "source_updated_at",
    "slot",
    "unread",
    "first_seen_at",
    "updated_at",
    "terminal_at",
    "acked_at",
    "released_at",
)


class SnapshotState(NamedTuple):
    """Revision, health, and active rows read in one SQLite transaction."""

    revision: int
    health: RegistryHealth
    flagged_handles: tuple[str, ...]
    rows: tuple[SessionRow, ...]


def default_state_path() -> Path:
    """Production database location: XDG data dir, never under ``~/.hermes``."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "ghost-deck" / "deck.sqlite3"


def _require_private_dir(state_dir: Path) -> None:
    """Refuse a pre-existing state directory that is not owner-private.

    Deck never chmods a directory it did not create: tightening a
    caller-supplied parent (worst case ``/tmp`` or ``$HOME``) would be
    dangerous, and for system directories impossible.
    """
    info = state_dir.stat()
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != os.geteuid() or mode & 0o077:
        raise PermissionError(
            f"state directory {state_dir} is not private (mode {mode:o}); Ghost Deck keeps "
            "its database in an owner-only (0700) directory it owns. Point --state inside "
            "a private directory (e.g. one made with `mktemp -d`) or use the default "
            f"location {default_state_path()}"
        )


def _row_to_session(row: sqlite3.Row) -> SessionRow:
    return SessionRow(
        uid=row["uid"],
        handle=row["handle"],
        cursor_session_id=row["cursor_session_id"],
        latest_run_id=row["latest_run_id"],
        repo=row["repo"],
        repo_url=row["repo_url"],
        runtime=row["runtime"],
        agents_ui_url=row["agents_ui_url"],
        status=DeckStatus(row["status"]),
        source_status=row["source_status"],
        source_updated_at=row["source_updated_at"],
        slot=row["slot"],
        unread=bool(row["unread"]),
        first_seen_at=row["first_seen_at"],
        updated_at=row["updated_at"],
        terminal_at=row["terminal_at"],
        acked_at=row["acked_at"],
        released_at=row["released_at"],
    )


def _session_params(row: SessionRow) -> dict[str, str | int | float | None]:
    params = row.model_dump(mode="python")
    params["status"] = row.status.value
    params["unread"] = int(row.unread)
    return cast("dict[str, str | int | float | None]", params)


class DeckStore:
    """Typed access to one Ghost Deck SQLite database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: str | Path) -> DeckStore:
        db_path = Path(path)
        state_dir = db_path.parent
        try:
            # A directory Deck creates is private from birth (0700 minus
            # umask, then normalized), so a concurrent open racing this one
            # never observes a loose intermediate state.
            state_dir.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            _require_private_dir(state_dir)
        else:
            os.chmod(state_dir, 0o700)
        # Create (or tighten) the database file with owner-only permissions
        # *before* SQLite touches it: the WAL/SHM sidecars inherit the
        # database file's mode, and the 0700 directory covers them anyway.
        fd = os.open(db_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(db_path, 0o600)
        # Serialize connection initialization across concurrent opens with a
        # blocking advisory lock. SQLite's busy handler does NOT cover the
        # rollback->WAL journal-mode transition: that switch takes an
        # exclusive pager lock on a lock-upgrade path that returns
        # SQLITE_BUSY immediately (deadlock avoidance), so simultaneous
        # first opens intermittently fail regardless of busy_timeout. The
        # flock is released automatically when the descriptor closes, even
        # on crash, and lives inside the 0700 state directory.
        lock_path = db_path.with_name(db_path.name + ".init-lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            # busy_timeout still matters for runtime write contention; set it
            # before any statement that can take locks.
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            store = cls(conn)
            store._migrate()
        finally:
            os.close(lock_fd)
        return store

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> DeckStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _user_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        for target, statements in enumerate(_MIGRATIONS, start=1):
            if self._user_version() >= target:
                continue
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # Recheck under the write lock: a concurrent open may have
                # applied this migration between the check and the BEGIN.
                if self._user_version() < target:
                    for statement in statements:
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version = {target:d}")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    @contextmanager
    def write(self) -> Iterator[None]:
        """The one writer transaction wrapping a whole mutation.

        Commits on success, rolls back on any error. Callers bump the
        revision inside this context if — and only if — state changed.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- meta ---------------------------------------------------------------

    def _meta(self, key: str) -> str:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return cast(str, row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute("UPDATE meta SET value = ? WHERE key = ?", (value, key))

    def revision(self) -> int:
        return int(self._meta("revision"))

    def bump_revision(self) -> int:
        """Increment the snapshot revision. Only call for real state changes."""
        new = self.revision() + 1
        self._set_meta("revision", str(new))
        return new

    def registry_health(self) -> tuple[RegistryHealth, tuple[str, ...]]:
        health = RegistryHealth(self._meta("registry_health"))
        flagged = tuple(cast("list[str]", json.loads(self._meta("flagged_handles"))))
        return health, flagged

    def set_registry_health(self, health: RegistryHealth, flagged: tuple[str, ...]) -> bool:
        """Persist the latest registry-read health. Returns True if it changed."""
        if self.registry_health() == (health, flagged):
            return False
        self._set_meta("registry_health", health.value)
        self._set_meta("flagged_handles", json.dumps(list(flagged)))
        return True

    # -- sessions -----------------------------------------------------------

    def get(self, uid: str) -> SessionRow | None:
        row = self._conn.execute("SELECT * FROM sessions WHERE uid = ?", (uid,)).fetchone()
        return _row_to_session(row) if row is not None else None

    def active_by_handle(self, handle: str) -> SessionRow | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE handle = ? AND released_at IS NULL",
            (handle,),
        ).fetchone()
        return _row_to_session(row) if row is not None else None

    def was_released(self, handle: str, latest_run_id: str) -> bool:
        """Whether this exact dispatch was already tracked and released.

        The source registry keeps terminal entries for up to 7 days, so a
        released dispatch keeps reappearing in reads; this lookup lets the
        reconciler ignore it instead of resurrecting a dismissed session.
        """
        row = self._conn.execute(
            "SELECT 1 FROM sessions"
            " WHERE handle = ? AND latest_run_id = ? AND released_at IS NOT NULL"
            " LIMIT 1",
            (handle, latest_run_id),
        ).fetchone()
        return row is not None

    def active_rows(self) -> tuple[SessionRow, ...]:
        rows = self._conn.execute(
            "SELECT * FROM sessions WHERE released_at IS NULL ORDER BY slot"
        ).fetchall()
        return tuple(_row_to_session(row) for row in rows)

    def occupied_slots(self) -> frozenset[int]:
        rows = self._conn.execute("SELECT slot FROM sessions WHERE released_at IS NULL").fetchall()
        return frozenset(cast(int, row["slot"]) for row in rows)

    def snapshot_state(self) -> SnapshotState:
        """Revision, health, and active rows from one read transaction.

        Snapshots must never pair revision N with another commit's rows, so
        all three reads share a single SQLite transaction.
        """
        self._conn.execute("BEGIN")
        try:
            revision = self.revision()
            health, flagged = self.registry_health()
            rows = self.active_rows()
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return SnapshotState(revision=revision, health=health, flagged_handles=flagged, rows=rows)

    def insert(self, row: SessionRow) -> None:
        columns = ", ".join(_SESSION_COLUMNS)
        placeholders = ", ".join(f":{name}" for name in _SESSION_COLUMNS)
        self._conn.execute(
            f"INSERT INTO sessions ({columns}) VALUES ({placeholders})",
            _session_params(row),
        )

    def update(self, row: SessionRow) -> None:
        assignments = ", ".join(f"{name} = :{name}" for name in _SESSION_COLUMNS if name != "uid")
        self._conn.execute(
            f"UPDATE sessions SET {assignments} WHERE uid = :uid",
            _session_params(row),
        )
