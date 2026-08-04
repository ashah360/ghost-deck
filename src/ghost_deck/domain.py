"""Typed domain state for the Ghost Deck server core.

The domain layer is deliberately tiny: deterministic statuses, the durable
per-session row the SQLite store persists, and the registry-health vocabulary
surfaced in snapshots. Parsing of the external ghost_cursor registry lives in
:mod:`ghost_deck.registry`; nothing here touches I/O.

Timestamps are Unix epoch seconds (float), matching the source registry.
Global slots are 1-based: slot 1 maps to the first physical Agent Key.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

#: Version of the snapshot wire schema consumed by the Mac renderer.
PROTOCOL_VERSION = 1


class DeckStatus(StrEnum):
    """The only statuses Ghost Deck ever exposes. No other values exist."""

    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


#: Statuses that end a run. Terminal sessions become releasable after
#: acknowledgement (15 minutes) or unacknowledged expiry (7 days).
TERMINAL_STATUSES: frozenset[DeckStatus] = frozenset(
    {
        DeckStatus.COMPLETED,
        DeckStatus.FAILED,
        DeckStatus.TIMEOUT,
        DeckStatus.CANCELLED,
    }
)


def is_terminal(status: DeckStatus) -> bool:
    return status in TERMINAL_STATUSES


class RegistryHealth(StrEnum):
    """Outcome of the last registry read, surfaced in snapshots.

    A non-``OK`` read never erases previously reconciled state; it only
    flags that the source could not be observed.
    """

    OK = "ok"
    MISSING = "missing"
    MALFORMED = "malformed"


class SessionRow(BaseModel):
    """One durable Deck-tracked session as persisted in SQLite.

    ``uid`` is Deck-owned and survives agent/run identity replacement under a
    continuously tracked handle. ``slot`` is sticky for the row's lifetime;
    released rows keep their historical slot value but no longer occupy it.
    """

    model_config = ConfigDict(frozen=True)

    uid: str
    handle: str
    cursor_session_id: str | None
    latest_run_id: str
    task: str | None
    repo: str | None
    repo_url: str | None
    runtime: str | None
    agents_ui_url: str | None
    status: DeckStatus
    source_status: str
    source_updated_at: float | None
    slot: int
    unread: bool
    first_seen_at: float
    updated_at: float
    terminal_at: float | None
    acked_at: float | None
    released_at: float | None

    @property
    def active(self) -> bool:
        return self.released_at is None
