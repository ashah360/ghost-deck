"""Ghost Deck package."""

from .allocator import lowest_empty_slot
from .domain import (
    PROTOCOL_VERSION,
    DeckStatus,
    RegistryHealth,
    SessionRow,
    is_terminal,
)
from .lifecycle import (
    ACKED_RELEASE_SECONDS,
    UNACKED_RELEASE_SECONDS,
    AckResult,
    acknowledge,
    sweep,
)
from .reconcile import ReconcileResult, reconcile
from .registry import (
    RegistryReadResult,
    RegistryRecord,
    default_registry_path,
    load_registry,
)
from .snapshot import SlotView, Snapshot, SnapshotHealth, build_snapshot
from .store import DeckStore, default_state_path

__all__ = [
    "ACKED_RELEASE_SECONDS",
    "PROTOCOL_VERSION",
    "UNACKED_RELEASE_SECONDS",
    "AckResult",
    "DeckStatus",
    "DeckStore",
    "ReconcileResult",
    "RegistryHealth",
    "RegistryReadResult",
    "RegistryRecord",
    "SessionRow",
    "SlotView",
    "Snapshot",
    "SnapshotHealth",
    "acknowledge",
    "build_snapshot",
    "default_registry_path",
    "default_state_path",
    "is_terminal",
    "load_registry",
    "lowest_empty_slot",
    "reconcile",
    "sweep",
]
