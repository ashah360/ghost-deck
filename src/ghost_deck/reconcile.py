"""Registry-only reconciliation of ghost_cursor observations into Deck state.

One reconcile = one read result folded into the store inside a single writer
transaction. Governing behavior:

- A record's *first actual dispatch* creates a durable Deck UID and claims
  the lowest empty global slot, atomically with the insert.
- Slot assignments are sticky: metadata/status updates, terminal->running
  resumption, and agent/run identity replacement under a continuously
  tracked handle all preserve UID and slot.
- Reconciling the same registry content again is a no-op and does not bump
  the revision; the revision moves only for real state changes.
- A session *enters* terminal state (setting ``terminal_at``/``unread`` and
  clearing any acknowledgement) when its status becomes terminal or when a
  new run under the same handle is first observed already-terminal.
- Records that disappear from the registry stay in Deck state untouched;
  deletion/release is never inferred here.
- A dispatch is identified by ``(handle, latest_run_id)``. Once released, the
  same dispatch is never resurrected even though the source registry keeps
  terminal entries around for days; only a *new* run under the handle counts
  as handle reuse and gets a fresh UID and slot.
- A non-``OK`` registry read only updates recorded health — it never erases
  last-good session state.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict

from .allocator import lowest_empty_slot
from .domain import RegistryHealth, SessionRow, is_terminal
from .registry import RegistryReadResult, RegistryRecord
from .store import DeckStore


class ReconcileResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    changed: bool
    revision: int


def new_uid() -> str:
    """A fresh Deck-owned session UID (never derived from source identity)."""
    return uuid.uuid4().hex


def next_row(row: SessionRow, record: RegistryRecord, now: float) -> SessionRow:
    """Pure: the desired durable row after observing ``record``.

    Returns ``row`` itself when nothing real changed, so callers can use
    identity to detect no-ops. UID, handle, slot, and ``first_seen_at``
    are never touched.
    """
    entering_terminal = is_terminal(record.status) and (
        not is_terminal(row.status) or row.latest_run_id != record.latest_run_id
    )
    resuming = is_terminal(row.status) and not is_terminal(record.status)

    updates: dict[str, object] = {
        "cursor_session_id": record.cursor_session_id,
        "latest_run_id": record.latest_run_id,
        "task": record.task,
        "repo": record.repo,
        "repo_url": record.repo_url,
        "runtime": record.runtime,
        "agents_ui_url": record.agents_ui_url,
        "status": record.status,
        "source_status": record.source_status,
        "source_updated_at": record.updated_at,
    }
    if entering_terminal:
        updates.update(terminal_at=now, unread=True, acked_at=None)
    elif resuming:
        updates.update(terminal_at=None, unread=False, acked_at=None)

    candidate = row.model_copy(update=updates)
    if candidate == row:
        return row
    return candidate.model_copy(update={"updated_at": now})


def fresh_row(record: RegistryRecord, slot: int, now: float) -> SessionRow:
    """Pure: the durable row for a newly dispatch-visible session."""
    terminal = is_terminal(record.status)
    return SessionRow(
        uid=new_uid(),
        handle=record.handle,
        cursor_session_id=record.cursor_session_id,
        latest_run_id=record.latest_run_id,
        task=record.task,
        repo=record.repo,
        repo_url=record.repo_url,
        runtime=record.runtime,
        agents_ui_url=record.agents_ui_url,
        status=record.status,
        source_status=record.source_status,
        source_updated_at=record.updated_at,
        slot=slot,
        unread=terminal,
        first_seen_at=now,
        updated_at=now,
        terminal_at=now if terminal else None,
        acked_at=None,
        released_at=None,
    )


def reconcile(store: DeckStore, read: RegistryReadResult, now: float) -> ReconcileResult:
    """Fold one registry read into the store in a single transaction."""
    changed = False
    with store.write():
        if store.set_registry_health(read.health, read.flagged_handles):
            changed = True
        if read.health is RegistryHealth.OK:
            for record in read.records:
                existing = store.active_by_handle(record.handle)
                if existing is None:
                    if store.was_released(record.handle, record.latest_run_id):
                        continue  # dismissed dispatch still present in the source
                    slot = lowest_empty_slot(store.occupied_slots())
                    store.insert(fresh_row(record, slot, now))
                    changed = True
                else:
                    desired = next_row(existing, record, now)
                    if desired is not existing:
                        store.update(desired)
                        changed = True
        if changed:
            store.bump_revision()
    return ReconcileResult(changed=changed, revision=store.revision())
