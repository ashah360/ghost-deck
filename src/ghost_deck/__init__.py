"""Ghost Deck package."""

from .allocator import lowest_empty_slot
from .auth import default_token_path, ensure_token, token_matches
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
from .service import DeckService
from .snapshot import SlotView, Snapshot, SnapshotHealth, build_snapshot
from .store import DeckStore, default_state_path

__all__ = [
    "ACKED_RELEASE_SECONDS",
    "PROTOCOL_VERSION",
    "UNACKED_RELEASE_SECONDS",
    "AckResult",
    "DeckService",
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
    "default_token_path",
    "ensure_token",
    "is_terminal",
    "load_registry",
    "lowest_empty_slot",
    "reconcile",
    "sweep",
    "token_matches",
]
