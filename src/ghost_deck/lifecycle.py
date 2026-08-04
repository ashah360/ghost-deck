"""Terminal acknowledgement and retention release.

Release policy (the only auto-release that exists):

- acknowledged terminal sessions release 15 minutes after acknowledgement,
- unacknowledged terminal sessions release 7 days after entering terminal,
- running (and idle) sessions never auto-release.

Releasing marks ``released_at`` and frees the session's global slot, leaving
a hole. Existing sessions never move; a later dispatch fills the lowest hole.
"""

from __future__ import annotations

from enum import StrEnum

from .domain import is_terminal
from .store import DeckStore

ACKED_RELEASE_SECONDS = 15 * 60
UNACKED_RELEASE_SECONDS = 7 * 24 * 3600


class AckResult(StrEnum):
    ACKNOWLEDGED = "acknowledged"
    ALREADY_ACKNOWLEDGED = "already_acknowledged"
    NOT_TERMINAL = "not_terminal"
    NOT_ACTIVE = "not_active"


def acknowledge(store: DeckStore, uid: str, now: float) -> AckResult:
    """Acknowledge one terminal session. Idempotent.

    Only the first acknowledgement mutates state (sets ``acked_at``, clears
    ``unread``) and bumps the revision; repeats are no-ops. Non-terminal
    sessions are never mutated. ``NOT_ACTIVE`` covers unknown and already
    released UIDs alike.
    """
    with store.write():
        row = store.get(uid)
        if row is None or row.released_at is not None:
            return AckResult.NOT_ACTIVE
        if not is_terminal(row.status):
            return AckResult.NOT_TERMINAL
        if row.acked_at is not None:
            return AckResult.ALREADY_ACKNOWLEDGED
        store.update(row.model_copy(update={"acked_at": now, "unread": False, "updated_at": now}))
        store.bump_revision()
        return AckResult.ACKNOWLEDGED


def sweep(store: DeckStore, now: float) -> tuple[str, ...]:
    """Release every terminal session past its retention boundary.

    Returns the released UIDs. One transaction, one revision bump when
    anything released; a sweep that releases nothing is a pure no-op.
    """
    released: list[str] = []
    with store.write():
        for row in store.active_rows():
            if not is_terminal(row.status) or row.terminal_at is None:
                continue
            if row.acked_at is not None:
                due = now - row.acked_at >= ACKED_RELEASE_SECONDS
            else:
                due = now - row.terminal_at >= UNACKED_RELEASE_SECONDS
            if due:
                store.update(row.model_copy(update={"released_at": now, "updated_at": now}))
                released.append(row.uid)
        if released:
            store.bump_revision()
    return tuple(released)
