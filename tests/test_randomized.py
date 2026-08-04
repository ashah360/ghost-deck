"""One deterministic randomized operation sequence over the whole core.

Drives a modeled source registry through dispatches, status flips, run
replacements, prunes, acknowledgements, time jumps, sweeps, and reconciles,
asserting the governing invariants after every step:

- active slots are unique,
- a UID's slot never changes once assigned (no shifting, no compaction),
- at most one active session per handle,
- released sessions never come back,
- the revision is monotonic and re-reading the same registry is a no-op.
"""

from __future__ import annotations

import random

from conftest import make_record, ok_read

from ghost_deck.domain import DeckStatus, is_terminal
from ghost_deck.lifecycle import acknowledge, sweep
from ghost_deck.reconcile import reconcile
from ghost_deck.registry import RegistryReadResult
from ghost_deck.store import DeckStore

_TERMINALS = (
    DeckStatus.COMPLETED,
    DeckStatus.FAILED,
    DeckStatus.CANCELLED,
    DeckStatus.TIMEOUT,
)


def test_randomized_operation_sequence_upholds_invariants(store: DeckStore) -> None:
    rng = random.Random(0xDEC6)
    now = 1_785_000_000.0
    source: dict[str, tuple[DeckStatus, int]] = {}  # handle -> (status, run number)
    handle_seq = 0
    run_seq = 0

    slot_by_uid: dict[str, int] = {}
    released_uids: set[str] = set()
    last_revision = store.revision()

    def registry_read() -> RegistryReadResult:
        return ok_read(
            *(
                make_record(
                    handle,
                    status,
                    latest_run_id=f"run-{run}",
                    cursor_session_id=f"bc-{run}",
                )
                for handle, (status, run) in source.items()
            )
        )

    def check_invariants() -> None:
        nonlocal last_revision
        rows = store.active_rows()
        slots = [row.slot for row in rows]
        assert len(slots) == len(set(slots)), "duplicate active slots"
        handles = [row.handle for row in rows]
        assert len(handles) == len(set(handles)), "duplicate active handles"
        for row in rows:
            assert row.uid not in released_uids, "released session came back"
            assert slot_by_uid.setdefault(row.uid, row.slot) == row.slot, "slot shifted"
        assert store.revision() >= last_revision, "revision went backwards"
        last_revision = store.revision()

    for _ in range(400):
        op = rng.random()
        if op < 0.20:  # new dispatch
            handle_seq += 1
            run_seq += 1
            source[f"handle-{handle_seq}"] = (DeckStatus.RUNNING, run_seq)
        elif op < 0.40 and source:  # status flip / run replacement in the source
            handle = rng.choice(sorted(source))
            status, run = source[handle]
            if is_terminal(status) and rng.random() < 0.5:
                source[handle] = (DeckStatus.RUNNING, run)  # same run resumes
            elif is_terminal(status):
                run_seq += 1
                source[handle] = (DeckStatus.RUNNING, run_seq)  # replacement run
            else:
                source[handle] = (rng.choice(_TERMINALS), run)
        elif op < 0.50 and source:  # source prunes an old terminal entry
            handle = rng.choice(sorted(source))
            if is_terminal(source[handle][0]):
                del source[handle]
        elif op < 0.62:  # acknowledge a random active terminal session
            terminal_rows = [row for row in store.active_rows() if is_terminal(row.status)]
            if terminal_rows:
                acknowledge(store, rng.choice(terminal_rows).uid, now)
        elif op < 0.75:  # time passes, retention sweeps
            now += rng.choice((60.0, 16 * 60.0, 8 * 24 * 3600.0))
            released_uids.update(sweep(store, now))
        else:  # reconcile, then prove re-reading is a no-op
            now += 1.0
            read = registry_read()
            reconcile(store, read, now)
            check_invariants()
            repeat = reconcile(store, read, now + 0.5)
            assert repeat.changed is False, "same registry read must be a no-op"
        check_invariants()

    # The sequence must have actually exercised the interesting paths.
    assert released_uids, "sequence never released a session"
    assert len(slot_by_uid) > len(store.active_rows()), "sequence never reused a slot"
